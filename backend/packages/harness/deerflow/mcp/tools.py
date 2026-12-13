"""Load MCP tools using langchain-mcp-adapters with stdio session pooling."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from langgraph.config import get_config

from deerflow.config.extensions_config import ExtensionsConfig, McpServerConfig, resolve_effective_mcp_routing
from deerflow.config.paths import VIRTUAL_PATH_PREFIX, Paths, get_paths
from deerflow.constants import DEFAULT_MCP_SESSION_INIT_TIMEOUT, MCP_TMP_SUBDIR
from deerflow.mcp.client import build_server_params, build_servers_config, deployment_transport_verifier, guard_mcp_http_connection, guard_personal_http_connection, mcp_http_request_scope, stdio_binding_fingerprint, without_env_var
from deerflow.mcp.headers import apply_header_overrides
from deerflow.mcp.interceptors import build_mcp_tool_interceptors, compose_tool_interceptors
from deerflow.mcp.oauth import OAuthTokenManager, build_oauth_tool_interceptor, get_initial_oauth_headers
from deerflow.mcp.session_pool import (
    MCPPoolDomain,
    MCPSessionPool,
    ServerBinding,
    StaleMCPBindingError,
    call_pooled_session_tool,
    get_session_pool,
)
from deerflow.mcp.tasks import ORDINARY_MCP_TASK_DRIVER, TaskSubmitRequest
from deerflow.mcp.tasks.runtime import (
    McpTaskConfigurationError,
    frozen_task_server_conflicts,
    get_mcp_task_oauth_token_manager,
    get_mcp_task_submitter,
    validate_mcp_task_config_snapshot,
)
from deerflow.mcp.user_scoped_auth import resolve_stdio_user_connection
from deerflow.mcp_scope import mcp_session_scope_key, runtime_thread_incarnation
from deerflow.reflection import resolve_variable
from deerflow.runtime.user_context import is_ownerless_subagent, resolve_runtime_owner, resolve_runtime_user_id
from deerflow.tools.mcp_metadata import tag_mcp_routing, tag_mcp_tool
from deerflow.tools.resource_placeholder import model_visible_location, resource_placeholder_text
from deerflow.tools.sync import make_sync_tool_wrapper
from deerflow.tools.types import Runtime

logger = logging.getLogger(__name__)
# MCP tool names arrive verbatim from external (potentially hostile/compromised)
# servers. A tool name is only ever a function identifier: the provider's
# function-calling API validates it against this same charset at bind time. But
# deferred (tool_search) MCP tools are withheld from binding, so that provider
# check never runs on their names — they only ever live in the system-prompt
# string, where a crafted name (newlines, markdown, angle brackets) could forge
# framework prompt structure. Canonicalizing at the load boundary constrains
# both bound and deferred names to the same safe identifier charset, mirroring
# the load-time validation skill names get (skills/storage/skill_storage.py).
_VALID_MCP_TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]+$")

# Matches local-file references embedded in free text returned by an MCP server.
# Some servers (notably Playwright's ``browser_take_screenshot``) report saved
# files only as text/markdown links rather than ``ResourceLink`` blocks. Those
# references may be absolute paths, ``file://`` URIs, or paths relative to the
# server process cwd (e.g. ``temp/page.yml``, ``./shot.png``). Each match is
# only rewritten when it resolves to an existing file inside the thread's
# user-data tree. URL spans are excluded before applying the path matchers so
# a URL query/fragment cannot be mistaken for a generated local file.
_LOCAL_PATH_IN_TEXT_RE = re.compile(
    r"(?:file://)?/[^\s'\"<>|*?]+"  # POSIX absolute path or file:// URI
    r"|file://[A-Za-z]:[^\s'\"<>|*?]+"  # file://C:/… — some Windows tools skip the third slash
    # Windows drive-qualified absolute path; the lookbehind keeps a word
    # character before the colon (file:/…, id:/…) on the earlier alternatives
    r"|(?<![\w.-])[A-Za-z]:[\\/][^\s'\"<>|*?]+"
    # path relative to the server cwd (Windows servers print "\" separators)
    r"|(?:\.{0,2}[\\/]|[\w.-]+[\\/])[^\s'\"<>|*?]+"
)

# Require :// so labels such as "Saved:temp/page.yml" remain local references.
# At least two scheme characters leave Windows drive paths to local handling.
_URL_SCHEME_IN_TEXT_RE = re.compile(r"(?<![\w.+/\\-])(?P<scheme>[A-Za-z][A-Za-z0-9+.-]+)://")

# Trailing characters that are punctuation/markup rather than part of a path.
_TEXT_PATH_TRAILING_CHARS = ".,;:!?)]}>\"'`"

_FILE_SNAPSHOT = dict[Path, tuple[int, int]]


def _local_path_from_uri(uri: str, *, base_dir: Path | None = None) -> Path | None:
    """Return an absolute local filesystem ``Path`` if *uri* points to a local
    file, otherwise ``None``.

    Accepts bare paths and ``file://`` URIs. Remote URIs
    (``http``/``https``/``data``/...) return ``None`` so the caller leaves them
    untouched. Relative paths are resolved only when *base_dir* is supplied.
    """
    if not uri:
        return None
    try:
        parsed = urlparse(uri)
    except ValueError:
        return None
    if parsed.scheme == "file":
        # url2pathname converts the "/C:/..." form a file URI's path takes on
        # Windows into a drive-qualified "C:\..." path; on POSIX it is identity.
        # It already percent-decodes, so no extra unquote here, and it can
        # reject odd Windows spellings with OSError — leave those untouched.
        netloc = parsed.netloc
        if netloc and netloc.lower() != "localhost":
            # Some Windows tools emit file://C:/… (two slashes): the drive
            # lands in the URI authority. Any other host is not a local file.
            if len(netloc) != 2 or not netloc[0].isalpha() or netloc[1] != ":":
                return None
            url_path = f"/{netloc}{parsed.path}"
        else:
            url_path = parsed.path
        try:
            raw = url2pathname(url_path)
        except OSError:
            return None
    elif len(parsed.scheme) == 1 and parsed.scheme.isalpha():
        # urlparse reads a Windows drive prefix ("C:\...") as the URI scheme;
        # the original string is a bare local path, not a remote URI.
        raw = uri
    elif parsed.scheme == "":
        raw = uri
    else:
        return None
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        if base_dir is None:
            return None
        path = base_dir / path
    return path


def _local_uri_to_virtual_path(
    uri: str,
    *,
    thread_id: str,
    user_id: str,
    source_base_dir: Path | None = None,
) -> str | None:
    """Translate a local file reference into its ``/mnt/user-data/...`` virtual path.

    Stdio MCP servers run with their cwd and temp dir pinned inside the thread's
    mounted user-data tree (see :func:`_make_session_pool_tool`), so the files
    they produce already live somewhere the sandbox/artifact API can serve — the
    only thing missing is the virtual prefix the rest of DeerFlow addresses them
    by. This performs that purely deterministic host→virtual mapping: no copy, no
    trusted-root list, and no exposure of files outside the thread's own tree.

    Returns ``None`` (so the caller leaves the reference untouched) when the URI
    is remote, cannot be resolved, points outside this thread's user-data tree,
    or does not name an existing file. Relative references are resolved against
    *source_base_dir* (the server's cwd).
    """
    src = _local_path_from_uri(uri, base_dir=source_base_dir)
    if src is None:
        return None

    try:
        real = src.resolve()
        if not real.is_file():
            return None
    except OSError:
        return None

    try:
        user_data_root = get_paths().sandbox_user_data_dir(thread_id, user_id=user_id).resolve()
    except OSError:
        return None

    try:
        relative = real.relative_to(user_data_root)
    except ValueError:
        # The file lives outside this thread's user-data mount; we cannot
        # express it as a virtual path, so leave the original reference as-is.
        logger.debug("MCP path rewrite skipped outside user-data tree: %s", real)
        return None

    virtual_path = f"{VIRTUAL_PATH_PREFIX}/{relative.as_posix()}"
    logger.debug("MCP path rewrite: %s -> %s", real, virtual_path)
    return virtual_path


def _snapshot_workspace_files(root: Path) -> _FILE_SNAPSHOT:
    """Return a lightweight snapshot of regular files under *root*."""
    snapshot: _FILE_SNAPSHOT = {}
    if not root.exists():
        return snapshot

    try:
        candidates = root.rglob("*")
        for path in candidates:
            try:
                stat = path.stat()
            except OSError:
                continue
            if path.is_file():
                snapshot[path] = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return snapshot
    return snapshot


def _changed_workspace_files(root: Path, before: _FILE_SNAPSHOT) -> list[Path]:
    """Return files under *root* that were created or modified since *before*."""
    after = _snapshot_workspace_files(root)
    return [path for path, signature in after.items() if before.get(path) != signature]


def _prepare_stdio_workspace(paths: Paths, *, thread_id: str, user_id: str) -> tuple[Path, Path, _FILE_SNAPSHOT]:
    """Prepare the thread workspace for a pinned stdio MCP subprocess.

    Bundles all the synchronous filesystem work (dir creation, temp-dir prep,
    and the pre-call snapshot) into one helper so the caller can run it off the
    event loop via :func:`asyncio.to_thread`. Returns the workspace cwd, the
    pinned temp dir, and the pre-call file snapshot.
    """
    paths.ensure_thread_dirs(thread_id, user_id=user_id)
    source_base_dir = paths.sandbox_work_dir(thread_id, user_id=user_id)
    tmp_dir = source_base_dir / MCP_TMP_SUBDIR
    try:
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir.chmod(0o700)
    except OSError:
        logger.warning("Failed to prepare MCP temp dir: %s", tmp_dir, exc_info=True)
    before_files = _snapshot_workspace_files(source_base_dir)
    return source_base_dir, tmp_dir, before_files


def _result_has_text_content(call_tool_result: Any) -> bool:
    """Return ``True`` when text content can use the workspace snapshot.

    Include the JSON fallback for successful structured-only results. Other
    non-text results can skip the second workspace walk.
    """
    from mcp.types import EmbeddedResource, TextContent, TextResourceContents

    content = getattr(call_tool_result, "content", None)
    if not content:
        return not getattr(call_tool_result, "isError", False) and bool(getattr(call_tool_result, "structuredContent", None))
    for item in content:
        if isinstance(item, TextContent):
            return True
        if isinstance(item, EmbeddedResource) and isinstance(item.resource, TextResourceContents):
            return True
    return False


def _sub_outside_remote_urls(pattern: re.Pattern[str], replacement: Callable[[re.Match[str]], str], text: str) -> tuple[str, int]:
    """Apply a local-file substitution outside explicit non-file URLs."""
    parts: list[str] = []
    previous_end = 0
    count = 0
    search_from = 0
    while match := _URL_SCHEME_IN_TEXT_RE.search(text, search_from):
        end = match.end()
        prefix_start = match.start()
        single_quoted = prefix_start > 0 and text[prefix_start - 1] == "'"
        while prefix_start > 0 and text[prefix_start - 1].isspace():
            prefix_start -= 1
        in_markdown_link = text[max(0, prefix_start - 2) : prefix_start] == "]("
        depth = 0
        escaped = False
        while end < len(text):
            char = text[end]
            if char.isspace() or (char in '<>"`|' and not escaped):
                break
            # An apostrophe is a delimiter only for a single-quoted URL.
            if single_quoted and char == "'" and not escaped:
                break
            # Stop at the Markdown destination's closing paren, not at balanced
            # or escaped parentheses inside the URL. Adjacent links stay local.
            if in_markdown_link and not escaped:
                if char == "(":
                    depth += 1
                elif char == ")":
                    if depth == 0:
                        break
                    depth -= 1
            escaped = char == "\\" and not escaped
            end += 1
        search_from = end
        if match.group("scheme").lower() == "file":
            continue
        rewritten, substitutions = pattern.subn(replacement, text[previous_end : match.start()])
        parts.extend((rewritten, text[match.start() : end]))
        count += substitutions
        previous_end = end
    rewritten, substitutions = pattern.subn(replacement, text[previous_end:])
    parts.append(rewritten)
    return "".join(parts), count + substitutions


def _rewrite_unique_bare_filenames(
    text: str,
    *,
    changed_files: Iterable[Path],
    thread_id: str,
    user_id: str,
    source_base_dir: Path | None = None,
) -> str:
    """Rewrite bare filenames only when this call produced a unique match.

    A response like ``Saved as page-2026.yml`` is not structurally a path. The
    only safe way to interpret it is to correlate the filename with files
    created/modified by this exact tool call, and rewrite only when the basename
    maps to exactly one file inside this thread's mounted user-data tree.
    """
    candidates: dict[str, list[str]] = {}
    for path in changed_files:
        if path.name not in text:
            continue
        virtual_path = _local_uri_to_virtual_path(
            str(path),
            thread_id=thread_id,
            user_id=user_id,
            source_base_dir=source_base_dir,
        )
        if virtual_path is None:
            continue
        candidates.setdefault(path.name, []).append(virtual_path)

    unique = {name: paths[0] for name, paths in candidates.items() if len(set(paths)) == 1}
    if not unique:
        if candidates:
            logger.debug("MCP bare filename rewrite skipped: no unique candidate in %s", sorted(candidates))
        else:
            logger.debug("MCP bare filename rewrite skipped: no snapshot candidates")
        return text

    rewritten = text
    for name in sorted(unique, key=len, reverse=True):
        # Do not rewrite inside longer paths/words, with either path separator.
        # A final sentence period is allowed, but ".bak" or another segment is not.
        pattern = re.compile(rf"(?<![\w./\\-]){re.escape(name)}(?!(?:[\w/\\-]|\.[\w]))")
        # A callable replacement, not a template: the virtual path is built from
        # the real file's relative path, where a backslash is an ordinary
        # character, so it must never be read as a regex escape.
        rewritten_text, count = _sub_outside_remote_urls(pattern, lambda _match: unique[name], rewritten)
        if count:
            logger.debug("MCP bare filename rewrite: %s -> %s", name, unique[name])
        rewritten = rewritten_text
    return rewritten


def _rewrite_changed_paths_with_spaces(
    text: str,
    *,
    changed_files: Iterable[Path],
    thread_id: str,
    user_id: str,
    source_base_dir: Path | None,
) -> str:
    """Rewrite changed paths with spaces only at unambiguous text boundaries."""
    candidates: dict[str, set[str]] = {}
    for path in changed_files:
        spellings = [str(path)]
        if path.anchor == "/":
            # Some servers print file URIs without percent-encoding spaces.
            spellings.extend((f"file:{path}", f"file://{path}"))
        if source_base_dir is not None:
            try:
                relative = path.relative_to(source_base_dir).as_posix()
            except ValueError:
                pass
            else:
                spellings.extend((relative, f"./{relative}"))
        matching_spellings = [spelling for spelling in spellings if any(char.isspace() for char in spelling) and spelling in text]
        if not matching_spellings:
            continue
        virtual_path = _local_uri_to_virtual_path(str(path), thread_id=thread_id, user_id=user_id)
        if virtual_path is None:
            continue
        for spelling in matching_spellings:
            candidates.setdefault(spelling, set()).add(virtual_path)

    rewritten = text
    for spelling in sorted(candidates, key=len, reverse=True):
        destinations = candidates[spelling]
        if len(destinations) != 1 or spelling not in rewritten:
            continue
        # Whitespace after an unquoted spelling may continue a longer filename.
        # Require punctuation or the end of the text instead of rewriting a prefix.
        pattern = re.compile(rf"(?<![\w./\\-]){re.escape(spelling)}(?!(?:[\w\s/\\-]|\.[\w]))")
        replacement = next(iter(destinations))
        rewritten, _ = _sub_outside_remote_urls(pattern, lambda _match: replacement, rewritten)
    return rewritten


def _rewrite_local_paths_in_text(
    text: str,
    *,
    thread_id: str,
    user_id: str,
    source_base_dir: Path | None = None,
    changed_files: Iterable[Path] | None = None,
) -> str:
    """Best-effort rewrite of local file references found in free text.

    Some MCP servers (notably Playwright's ``browser_take_screenshot``) report
    the saved file only as free text — e.g. ``Took the screenshot and saved it
    as temp/page-2026.png`` — instead of a ``ResourceLink``. Free text is not a
    reliable protocol, so this is deliberately conservative: every candidate
    token is handed to :func:`_local_uri_to_virtual_path`, which only rewrites
    it when it resolves to an existing file inside this thread's user-data tree.
    Tokens that are not real paths (or point elsewhere) are left exactly as they
    were. Explicit non-file URLs are preserved in every pass, even if a query or
    fragment happens to contain a path or filename that exists locally.
    """
    translated_by_source: dict[str, str | None] = {}

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        # A path can end a sentence ("saved as temp/a.png."); strip trailing
        # punctuation and restore it after the (possibly rewritten) path.
        stripped = token.rstrip(_TEXT_PATH_TRAILING_CHARS)
        trailing = token[len(stripped) :]
        if stripped not in translated_by_source:
            translated_by_source[stripped] = _local_uri_to_virtual_path(
                stripped,
                thread_id=thread_id,
                user_id=user_id,
                source_base_dir=source_base_dir,
            )
        rewritten = translated_by_source[stripped]
        if rewritten is None:
            return token
        return f"{rewritten}{trailing}"

    if changed_files is not None:
        changed_files = list(changed_files)
        text = _rewrite_changed_paths_with_spaces(
            text,
            changed_files=changed_files,
            thread_id=thread_id,
            user_id=user_id,
            source_base_dir=source_base_dir,
        )

    rewritten, _ = _sub_outside_remote_urls(_LOCAL_PATH_IN_TEXT_RE, _replace, text)
    if changed_files is None:
        return rewritten
    return _rewrite_unique_bare_filenames(
        rewritten,
        changed_files=changed_files,
        thread_id=thread_id,
        user_id=user_id,
        source_base_dir=source_base_dir,
    )


def _extract_thread_id(runtime: Runtime | None) -> str:
    """Extract thread_id from the injected tool runtime or LangGraph config."""
    if runtime is not None:
        tid = runtime.context.get("thread_id") if runtime.context else None
        if tid is not None:
            return str(tid)
        config = runtime.config or {}
        tid = config.get("configurable", {}).get("thread_id")
        if tid is not None:
            return str(tid)

    try:
        tid = get_config().get("configurable", {}).get("thread_id")
        return str(tid) if tid is not None else "default"
    except RuntimeError:
        return "default"


def _describe_non_text_result(blocks: list[dict[str, Any]]) -> str:
    """Name the non-text blocks of an error result without their payloads.

    The tool error reported to the model is built from the result's text
    blocks. An error result that carries only images or files has none, and
    stringifying the blocks instead would put their base64 payload into the
    model-visible message (and into the checkpointed ToolMessage). Report the
    block kinds and MIME types, which is all the model can act on anyway.
    """
    parts: list[str] = []
    for block in blocks:
        kind = block.get("type", "unknown")
        mime_type = block.get("mime_type")
        parts.append(f"{kind} ({mime_type})" if mime_type else str(kind))
    return ", ".join(parts)


def _convert_call_tool_result(
    call_tool_result: Any,
    *,
    thread_id: str | None = None,
    user_id: str | None = None,
    source_base_dir: Path | None = None,
    changed_files: Iterable[Path] | None = None,
) -> Any:
    """Convert an MCP CallToolResult to the LangChain ``content_and_artifact`` format.

    Implements the same conversion logic as the adapter without relying on
    the private ``langchain_mcp_adapters.tools._convert_call_tool_result`` symbol.

    When ``thread_id`` and ``user_id`` are provided, local files referenced by
    ``ResourceLink`` blocks, plain text, or string values in the JSON fallback
    have their references translated from the host path to the
    ``/mnt/user-data/...`` virtual path so they can be resolved by the sandbox
    and artifact API. The files themselves are not copied — stdio servers run
    with their cwd/temp pinned inside the mounted tree, so they already live in
    a servable location. Remote URIs and files outside the thread's user-data
    tree are left untouched.

    ``ResourceLink`` items never become URL-sourced ``file`` blocks: Chat
    Completions message serialization rejects those, and once the result is
    checkpointed every later turn of the thread fails. An ``http(s)`` image
    link stays an image block; every other link (``ui://`` cards, local files
    at virtual paths, remote non-image links, unknown schemes) becomes a short
    text placeholder, and the link is preserved as structured data in the
    artifact under ``resource_links``. Placeholders never embed host
    filesystem paths: a link that stays unresolved (outside the thread's
    user-data tree, or no thread context) omits the location segment rather
    than leaking a raw ``file://`` URI or bare path, and non-referenceable
    ``data:``/``blob:`` URIs are dropped from the artifact channel too.
    """
    from langchain_core.messages import ToolMessage
    from langchain_core.messages.content import create_file_block, create_image_block, create_text_block
    from langchain_core.tools import ToolException
    from mcp.types import AudioContent, EmbeddedResource, ImageContent, ResourceLink, TextContent, TextResourceContents

    # Pass ToolMessage through directly (interceptor short-circuit).
    if isinstance(call_tool_result, ToolMessage):
        return call_tool_result, None

    # Pass LangGraph Command through directly when langgraph is installed.
    try:
        from langgraph.types import Command

        if isinstance(call_tool_result, Command):
            return call_tool_result, None
    except ImportError:
        # langgraph is optional; if unavailable, continue with standard MCP content conversion.
        pass

    if changed_files is not None:
        changed_files = tuple(changed_files)

    def _resolve_link_url(uri: str) -> str:
        if thread_id is None or user_id is None:
            return uri
        rewritten = _local_uri_to_virtual_path(uri, thread_id=thread_id, user_id=user_id, source_base_dir=source_base_dir)
        return rewritten if rewritten is not None else uri

    def _resolve_text(text: str) -> str:
        # Servers like Playwright report saved files only as plain text, with no
        # ResourceLink to hook into. Scan the text for local paths and translate
        # them so the produced files are readable through the sandbox/artifact API.
        if thread_id is None or user_id is None:
            return text
        return _rewrite_local_paths_in_text(
            text,
            thread_id=thread_id,
            user_id=user_id,
            source_base_dir=source_base_dir,
            changed_files=changed_files,
        )

    def _resolve_structured_paths(value: Any) -> Any:
        # Resolve values before JSON encoding escapes Windows path separators.
        if isinstance(value, str):
            return _resolve_text(value)
        if isinstance(value, list):
            return [_resolve_structured_paths(item) for item in value]
        if isinstance(value, dict):
            return {key: _resolve_structured_paths(item) for key, item in value.items()}
        return value

    # Convert MCP content blocks to LangChain content blocks.
    lc_content = []
    empty_resource_notice_count = 0
    resource_links: list[dict[str, Any]] = []
    is_error = bool(call_tool_result.isError)
    # Empty binary payloads cannot become LangChain blocks (``create_file_block``
    # rejects an empty base64 string). On an error result that would hide the
    # server's diagnostics, so name the shape in the fallback message instead.
    empty_binary_shapes: list[str] = []
    for item in call_tool_result.content:
        if isinstance(item, TextContent):
            lc_content.append(create_text_block(text=_resolve_text(item.text)))
        elif isinstance(item, ImageContent):
            if is_error and not item.data:
                empty_binary_shapes.append(f"image ({item.mimeType})")
                continue
            lc_content.append(create_image_block(base64=item.data, mime_type=item.mimeType))
        elif isinstance(item, AudioContent):
            raise NotImplementedError(f"AudioContent conversion to LangChain content blocks is not yet supported. Received audio with mime type: {item.mimeType}")
        elif isinstance(item, ResourceLink):
            mime = item.mimeType or None
            url = _resolve_link_url(str(item.uri))
            if mime and mime.startswith("image/") and url.lower().startswith(("http://", "https://")):
                lc_content.append(create_image_block(url=url, mime_type=mime))
            elif url.lower().startswith(("data:", "blob:")):
                # ``data:``/``blob:`` URIs never enter state: a ``data:`` URI
                # embeds the whole payload, so inlining it would put megabytes
                # of base64 into model-visible text and into checkpointed
                # ``resource_links``; a ``blob:`` URI names a browser-local
                # object nothing else can dereference. ``image/*`` links are
                # downgraded here too, by design: the conversion layer keeps
                # NEW inline payloads out of state, while the read-time
                # middleware passes persisted ``data:`` image blocks through
                # (it only heals blocks already in checkpoints). Neither is
                # referenceable, so the raw URI is dropped from the artifact
                # channel and the placeholder omits the location segment.
                lc_content.append(create_text_block(text=resource_placeholder_text(name=item.name or "unnamed", mime_type=mime)))
            else:
                # URL-sourced file blocks are rejected by Chat Completions
                # serialization (langchain-core), which bricks the thread once
                # the result is checkpointed. Downgrade every other link to a
                # text placeholder and keep the structured link in the artifact
                # channel. The placeholder shows the location only when the
                # resolved URL carries no host-path risk — a raw ``file://``
                # URI or bare host path is withheld from model-visible text
                # but still recorded in the artifact channel.
                lc_content.append(
                    create_text_block(
                        text=resource_placeholder_text(
                            name=item.name or "unnamed",
                            mime_type=mime,
                            url=model_visible_location(url),
                        )
                    )
                )
                resource_links.append({"name": item.name, "uri": url, "mime_type": mime})
        elif isinstance(item, EmbeddedResource):
            from mcp.types import BlobResourceContents

            res = item.resource
            if isinstance(res, TextResourceContents):
                lc_content.append(create_text_block(text=_resolve_text(res.text)))
            elif isinstance(res, BlobResourceContents):
                mime = res.mimeType or None
                if not res.blob:
                    if is_error:
                        kind = "image" if mime and mime.startswith("image/") else "file"
                        empty_binary_shapes.append(f"{kind} ({mime or 'application/octet-stream'})")
                    else:
                        lc_content.append(create_text_block(text=f"Empty resource ({mime or 'application/octet-stream'})."))
                        empty_resource_notice_count += 1
                    continue
                if mime and mime.startswith("image/"):
                    lc_content.append(create_image_block(base64=res.blob, mime_type=mime))
                else:
                    # ``BlobResourceContents.mimeType`` is optional in the MCP spec, but
                    # langchain-core refuses a base64 block without one. Degrade to a
                    # generic binary type instead of raising, so the rest of the result —
                    # including the text blocks the server returned — survives. The
                    # sibling ``ResourceLink`` branch already degrades the same way.
                    lc_content.append(
                        create_file_block(
                            base64=res.blob,
                            mime_type=mime or "application/octet-stream",
                        )
                    )
            else:
                lc_content.append(create_text_block(text=str(res)))
        else:
            lc_content.append(create_text_block(text=str(item)))

    if call_tool_result.isError:
        error_parts = [item["text"] for item in lc_content if isinstance(item, dict) and item.get("type") == "text"]
        if error_parts:
            raise ToolException("\n".join(error_parts))
        # No text block to report: describe the payload shapes instead of
        # stringifying the blocks, which would put image/file base64 into the
        # model-visible error message.
        described = _describe_non_text_result(lc_content)
        if empty_binary_shapes:
            described = ", ".join(filter(None, [described, ", ".join(empty_binary_shapes)]))
        message = "MCP tool returned an error result without text content"
        if described:
            message += f" ({described}); the payload is not shown"
        raise ToolException(message + ".")

    artifact = None
    if call_tool_result.structuredContent is not None:
        structured_content = call_tool_result.structuredContent
        artifact = {"structured_content": structured_content}
        # Generated notices must not suppress the structured-only result.
        if len(lc_content) == empty_resource_notice_count:
            projected = _resolve_structured_paths(structured_content) if thread_id is not None and user_id is not None else structured_content
            lc_content.append(create_text_block(text=json.dumps(projected, ensure_ascii=False)))
    if resource_links:
        if artifact is None:
            artifact = {}
        artifact["resource_links"] = resource_links

    return lc_content, artifact


async def _structured_only_text_interceptor(request: Any, handler: Callable[[Any], Any]) -> Any:
    """Add the JSON text fallback to a remote structured-only result.

    HTTP and SSE tools use the adapter's conversion, which keeps
    ``structuredContent`` only in the artifact, so a successful result with an
    empty ``content`` list would reach the model as an empty tool result. This
    gives it the same JSON text block that ``_convert_call_tool_result`` adds
    for stdio. The block is part of the stored ``ToolMessage``, so the tool
    output budget applies to it as it does to any other result.
    """
    from mcp.types import CallToolResult, TextContent

    result = await handler(request)
    if isinstance(result, CallToolResult) and not result.isError and not result.content and result.structuredContent is not None:
        text = json.dumps(result.structuredContent, ensure_ascii=False)
        return result.model_copy(update={"content": [TextContent(type="text", text=text)]})
    return result


def _resolve_session_init_timeout(server_cfg: Any) -> float | None:
    """Return the effective session-init timeout for *server_cfg*.

    ``None`` (an explicit opt-out) stays ``None``. Any other non-numeric value
    falls back to the default rather than being passed to ``asyncio.wait_for``
    (which would raise on it) or silently disabling the bound: pydantic
    guarantees a float for real configs, but configs built with mocks in tests
    can supply anything, and the fallback keeps the hang-protection in place.
    """
    value = server_cfg.session_init_timeout if server_cfg is not None else DEFAULT_MCP_SESSION_INIT_TIMEOUT
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_MCP_SESSION_INIT_TIMEOUT
    return float(value)


def _make_session_pool_tool(
    tool: BaseTool,
    server_name: str,
    connection: dict[str, Any],
    tool_interceptors: list[Any] | None = None,
    tool_call_timeout: float | None = None,
    session_init_timeout: float | None = None,
    tool_name_prefix: bool = True,
    ownership_domain: MCPPoolDomain = "deployment",
    *,
    pool: MCPSessionPool | None = None,
    binding: ServerBinding | None = None,
    stdio_user_id: str | None = None,
    stdio_user_auth_env_var: str | None = None,
) -> BaseTool:
    """Wrap an MCP tool so it reuses a persistent session from the pool.

    Replaces the per-call session creation with pool-managed sessions scoped
    by ``(server_name, user/thread/incarnation, ownership_domain)``. This ensures stateful MCP servers
    (e.g. Playwright) keep their state across tool calls within the same thread
    while staying isolated per user.

    The configured ``tool_interceptors`` (OAuth, custom) are preserved and
    applied on every call before invoking the pooled session.
    """
    # Strip only prefixes added by the adapter. An unprefixed server may expose
    # a tool whose own name happens to start with ``<server_name>_``.
    original_name = tool.name
    prefix = f"{server_name}_"
    if tool_name_prefix and original_name.startswith(prefix):
        original_name = original_name[len(prefix) :]

    if pool is None:
        pool = get_session_pool()
    base_connection = dict(connection)
    if stdio_user_id is not None:
        if not stdio_user_auth_env_var:
            raise ValueError(f"stdio MCP server '{server_name}' has no enabled user_auth environment mapping")
        base_connection = without_env_var(connection, stdio_user_auth_env_var)
    if binding is None and isinstance(pool, MCPSessionPool):
        binding = pool.ensure_binding(
            server_name,
            stdio_binding_fingerprint(base_connection, stdio_user_auth_env_var if stdio_user_id is not None else None),
            domain=ownership_domain,
        )
    effective_domain = binding.domain if binding is not None else ownership_domain

    async def call_with_persistent_session(
        deerflow_runtime: Runtime | None = None,
        **arguments: Any,
    ) -> Any:
        from langchain_core.tools import ToolException

        thread_id = _extract_thread_id(deerflow_runtime)
        user_id = resolve_runtime_user_id(deerflow_runtime)
        # Scope the pooled session by user *and* thread. Filesystem isolation is
        # per-(user_id, thread_id), so a thread_id alone could otherwise let two
        # users with a colliding thread_id share one stateful MCP session.
        thread_incarnation = runtime_thread_incarnation(deerflow_runtime)
        scope_key = mcp_session_scope_key(
            user_id=user_id,
            thread_id=thread_id,
            thread_incarnation=thread_incarnation,
        )
        session_connection = dict(connection)
        if stdio_user_id is not None:
            if user_id != stdio_user_id:
                raise ToolException("This MCP tool catalog belongs to another user")
            session_connection, credential_generation = await resolve_stdio_user_connection(
                server_name,
                user_id,
                base_connection,
                stdio_user_auth_env_var,
            )
            scope_key = mcp_session_scope_key(
                user_id=user_id,
                thread_id=thread_id,
                thread_incarnation=thread_incarnation,
                credential_generation=credential_generation,
            )
        # cwd/temp pinning and the workspace snapshot only matter for stdio
        # servers, which run as local subprocesses writing to a real filesystem.
        # SSE/HTTP servers have no local cwd to pin, so skip the filesystem work
        # entirely for them (avoids needless dir creation and recursive walks).
        is_stdio = session_connection.get("transport", "stdio") == "stdio"
        source_base_dir: Path | None = None
        process_cwd: Path | None = None
        before_files: _FILE_SNAPSHOT | None = None
        if is_stdio:
            paths = get_paths()
            # Bundle the synchronous filesystem prep (dir creation, temp-dir
            # setup, pre-call snapshot) and run it off the event loop — the
            # snapshot walks the whole workspace and would otherwise block.
            source_base_dir, tmp_dir, before_files = await asyncio.to_thread(_prepare_stdio_workspace, paths, thread_id=thread_id, user_id=user_id)
            # Stdio MCP servers resolve relative output links against their
            # process cwd. Keep that cwd inside the thread's mounted user-data
            # tree so files produced by tools like Playwright land where the
            # sandbox/artifact API can serve them and their references can be
            # translated to virtual paths.
            configured_cwd = session_connection.get("cwd", str(source_base_dir))
            session_connection["cwd"] = str(configured_cwd)
            process_cwd = Path(configured_cwd)
            # Pin the subprocess temp dir under the same mounted tree. Tools that
            # default to the OS temp dir (Node's os.tmpdir(), Python's tempfile,
            # many CLIs) then write inside user-data instead of an unreachable
            # host path — the tool-agnostic counterpart to fixing the cwd. Merge
            # rather than replace any operator-provided env.
            session_env = dict(session_connection.get("env") or {})
            session_env.setdefault("TMPDIR", str(tmp_dir))
            session_env.setdefault("TMP", str(tmp_dir))
            session_env.setdefault("TEMP", str(tmp_dir))
            session_connection["env"] = session_env

        async def verify_personal_session() -> None:
            from deerflow.mcp.personal_access import require_current_personal_connection

            await require_current_personal_connection(user_id, server_name)

        if effective_domain == "personal":
            await verify_personal_session()
        if binding is not None:
            session_request = pool.get_session(
                server_name,
                scope_key,
                session_connection,
                binding=binding,
                **({"verify_create": verify_personal_session} if effective_domain == "personal" else {}),
            )
        elif effective_domain == "deployment":
            # Compatibility for direct unit-test fakes that construct this
            # wrapper without going through get_mcp_tools(). Production
            # discovery always supplies the explicit binding above.
            session_request = pool.get_session(server_name, scope_key, session_connection)
        else:
            session_request = pool.get_session(
                server_name,
                scope_key,
                session_connection,
                domain=effective_domain,
            )
        if session_init_timeout is not None:
            # Cancellation here is safe: MCPSessionPool.get_session owns the
            # teardown of a session stuck mid-creation (it signals close and
            # waits for the owner task's __aexit__ to run in its own task),
            # so a hung server cannot leak a session or block the turn.
            try:
                session = await asyncio.wait_for(
                    session_request,
                    timeout=session_init_timeout,
                )
            except TimeoutError:
                # Surface the timeout at the same log level as discovery
                # timeouts: the tool call still fails with a TimeoutError the
                # model can react to, but operators need the WARNING to
                # diagnose tool-call failures caused by hung MCP sessions.
                logger.warning(
                    "MCP session initialization for server '%s' timed out after %.1fs",
                    server_name,
                    session_init_timeout,
                )
                raise
        else:
            session = await session_request

        domain_kwargs = {"domain": effective_domain} if effective_domain != "deployment" else {}

        # Build common call_tool kwargs once — only add keys when needed so
        # existing call-sites that assert on exact arguments are not affected.
        call_kwargs: dict[str, Any] = {}
        if tool_call_timeout:
            call_kwargs["read_timeout_seconds"] = timedelta(seconds=tool_call_timeout)

        if tool_interceptors:
            from langchain_mcp_adapters.interceptors import MCPToolCallRequest

            async def base_handler(request: MCPToolCallRequest) -> Any:
                # Preserve interceptor-injected headers for stdio MCP calls by
                # forwarding them through MCP call meta.
                kwargs = dict(call_kwargs)
                if request.headers:
                    if isinstance(request.headers, Mapping):
                        kwargs["meta"] = {"headers": dict(request.headers)}
                    else:
                        logger.warning("Ignoring MCP interceptor headers with unsupported type: %s", type(request.headers).__name__)
                return await call_pooled_session_tool(
                    session,
                    pool,
                    server_name=server_name,
                    scope_key=scope_key,
                    tool_name=request.name,
                    arguments=request.args,
                    call_kwargs=kwargs,
                    **domain_kwargs,
                )

            handler = compose_tool_interceptors(tool_interceptors, base_handler)

            request = MCPToolCallRequest(
                name=original_name,
                args=arguments,
                server_name=server_name,
                runtime=deerflow_runtime,
            )
            call_tool_result = await handler(request)
        else:
            call_tool_result = await call_pooled_session_tool(
                session,
                pool,
                server_name=server_name,
                scope_key=scope_key,
                tool_name=original_name,
                arguments=arguments,
                call_kwargs=call_kwargs,
                **domain_kwargs,
            )

        # The after-call snapshot diff correlates generated filenames in text,
        # including the structured-result fallback. Both the diff and path resolution
        # inside _convert_call_tool_result touch the filesystem, so run them off
        # the event loop.
        changed_files: list[Path] | None = None
        if is_stdio and before_files is not None and _result_has_text_content(call_tool_result):
            changed_files = await asyncio.to_thread(_changed_workspace_files, source_base_dir, before_files)
        return await asyncio.to_thread(
            _convert_call_tool_result,
            call_tool_result,
            thread_id=thread_id,
            user_id=user_id,
            source_base_dir=process_cwd,
            changed_files=changed_files,
        )

    return StructuredTool(
        name=tool.name,
        description=tool.description,
        args_schema=tool.args_schema,
        coroutine=call_with_persistent_session,
        response_format="content_and_artifact",
        metadata=tool.metadata,
    )


def _raw_mcp_tool_name(
    tool: BaseTool,
    *,
    server_name: str,
    tool_name_prefix: bool,
) -> str:
    prefix = f"{server_name}_"
    if tool_name_prefix and tool.name.startswith(prefix):
        return tool.name[len(prefix) :]
    return tool.name


def _make_background_submit_tool(
    tool: BaseTool,
    *,
    server_name: str,
    task_name: str,
    submit_tool: str,
    status_tool: str,
    cancel_tool: str,
    connection_scope: str,
    agent_auth: bool = False,
    requires_verified_owner: bool = False,
) -> BaseTool:
    background_contract = f"Submitted as durable background task {task_name!r}; returns a DeerFlow task ID immediately and status polling is handled automatically."

    async def submit_in_background(
        deerflow_runtime: Runtime | None = None,
        **arguments: Any,
    ) -> dict[str, Any]:
        # A detached worker cannot recover the live absence of an owner from
        # the compatibility storage ID recorded for this task.
        from deerflow.utils.assembly_io import check_assembly_cancelled

        check_assembly_cancelled()
        owner_verified = not is_ownerless_subagent(deerflow_runtime) and resolve_runtime_owner(deerflow_runtime) is not None
        if requires_verified_owner and not owner_verified:
            raise ToolException("This background MCP tool requires an identified owner")
        submitter = get_mcp_task_submitter()
        thread_id = _extract_thread_id(deerflow_runtime)
        user_id = resolve_runtime_user_id(deerflow_runtime)
        thread_incarnation = runtime_thread_incarnation(deerflow_runtime)
        context = deerflow_runtime.context if deerflow_runtime is not None and deerflow_runtime.context else {}
        run_id = context.get("run_id")
        tool_call_id = getattr(deerflow_runtime, "tool_call_id", None) if deerflow_runtime is not None else None
        from deerflow.mcp.agent_auth import task_agent_reference

        agent_reference = task_agent_reference(deerflow_runtime, server_name, required=agent_auth)
        created = await submitter.submit(
            driver_name=ORDINARY_MCP_TASK_DRIVER,
            request=TaskSubmitRequest(
                user_id=user_id,
                thread_id=thread_id,
                thread_incarnation=thread_incarnation,
                run_id=str(run_id) if run_id is not None else None,
                tool_call_id=str(tool_call_id) if tool_call_id is not None else None,
                server_name=server_name,
                task_name=task_name,
                arguments=arguments,
                driver_data={
                    "submit_tool": submit_tool,
                    "status_tool": status_tool,
                    "cancel_tool": cancel_tool,
                    "connection_scope": connection_scope,
                    "owner_verified": owner_verified,
                    **({"agent_auth": agent_reference} if agent_reference is not None else {}),
                },
            ),
        )
        return {
            "task_id": created["id"],
            "task_name": task_name,
            "status": created["status"],
            "message": "Task is running in the background.",
        }

    return StructuredTool(
        name=tool.name,
        description=(f"{tool.description}\n\n{background_contract}" if tool.description else background_contract),
        args_schema=tool.args_schema,
        coroutine=submit_in_background,
        metadata={**(tool.metadata or {}), "deerflow_mcp_durable_submit": True},
    )


def _configure_task_tools_for_server(
    tools: list[BaseTool],
    *,
    server_name: str,
    server_config: McpServerConfig,
    tool_name_prefix: bool,
    connection_scope: str = "deployment",
) -> list[BaseTool]:
    """Hide driver-only tools and replace submit with a durable wrapper."""
    if not server_config.task_toolsets:
        return tools

    by_raw_name = {
        _raw_mcp_tool_name(
            tool,
            server_name=server_name,
            tool_name_prefix=tool_name_prefix,
        ): tool
        for tool in tools
    }
    expected = {
        raw_name
        for toolset in server_config.task_toolsets
        for raw_name in (
            toolset.submit_tool,
            toolset.status_tool,
            toolset.cancel_tool,
        )
    }
    missing = sorted(expected - by_raw_name.keys())
    if missing:
        raise McpTaskConfigurationError(f"MCP server {server_name!r} task_toolsets reference missing raw tool(s): {', '.join(missing)}")

    hidden = {raw_name for toolset in server_config.task_toolsets for raw_name in (toolset.status_tool, toolset.cancel_tool)}
    submit_by_name = {toolset.submit_tool: toolset for toolset in server_config.task_toolsets}
    configured: list[BaseTool] = []
    requires_verified_owner = server_config.type in ("http", "sse") and server_config.user_auth is not None and server_config.user_auth.enabled
    for tool in tools:
        raw_name = _raw_mcp_tool_name(
            tool,
            server_name=server_name,
            tool_name_prefix=tool_name_prefix,
        )
        if raw_name in hidden:
            continue
        toolset = submit_by_name.get(raw_name)
        if toolset is None:
            configured.append(tool)
            continue
        configured.append(
            _make_background_submit_tool(
                tool,
                server_name=server_name,
                task_name=toolset.name,
                submit_tool=toolset.submit_tool,
                status_tool=toolset.status_tool,
                cancel_tool=toolset.cancel_tool,
                connection_scope=connection_scope,
                agent_auth=server_config.agent_auth,
                requires_verified_owner=requires_verified_owner,
            )
        )
    return configured


@dataclass(frozen=True, slots=True)
class ServerDiscoveryResult:
    """Successful tool discovery for one MCP server.

    A present entry with ``tools=()`` is a successful discovery of zero tools;
    a failed discovery is represented by the server's absence from the grouped
    mapping. ``pool``/``binding`` identify the exact stdio session owner a
    result was produced against and stay out of ``repr`` because they are
    secret-adjacent ownership handles.
    """

    tools: tuple[BaseTool, ...]
    pool: MCPSessionPool | None = field(default=None, repr=False)
    binding: ServerBinding | None = field(default=None, repr=False)


def _is_durable_submit(tool: BaseTool) -> bool:
    return (getattr(tool, "metadata", None) or {}).get("deerflow_mcp_durable_submit") is True


def _flatten_server_tool_groups(
    enabled_order: Collection[str],
    groups: Mapping[str, ServerDiscoveryResult],
    *,
    include_durable_submit: bool = True,
) -> list[BaseTool]:
    """Flatten grouped results in enabled-server declaration order.

    A tool whose bound name duplicates an earlier one is dropped with a
    warning naming the server whose tool survived. Server prefixes do not
    make bound names unique across servers (server ``a`` exposing ``b_x`` and
    server ``a_b`` exposing ``x`` both bind ``a_b_x``), and a duplicate name
    would reach the model as two same-named declarations, where the provider
    silently keeps only one. The surviving server is stable only while its
    discovery keeps succeeding: when the winner's discovery fails, its group
    is absent from both this flatten and the cache initializer's reuse path,
    so the later duplicate becomes served again and the implementation behind
    a bound name can alternate across cache generations with transient server
    health.

    The string checks below only cover a directly constructed
    ``ServerDiscoveryResult`` in tests: production tools always pass through
    ``_wrap_discovered_server_tools``, which guarantees a validated non-empty
    string name before a group can exist.
    """
    flattened: list[BaseTool] = []
    serving_server: dict[str, str] = {}
    dropped = 0
    for name in enabled_order:
        if name not in groups:
            continue
        for tool in groups[name].tools:
            if not include_durable_submit and _is_durable_submit(tool):
                continue
            bound_name = getattr(tool, "name", None)
            if isinstance(bound_name, str) and bound_name in serving_server:
                logger.warning(
                    "Dropping MCP tool %r from server '%s': its bound name is already served by server '%s'; publishing both would hand the model two same-named declarations.",
                    bound_name,
                    name,
                    serving_server[bound_name],
                )
                dropped += 1
                continue
            if isinstance(bound_name, str):
                serving_server[bound_name] = name
            flattened.append(tool)
    if dropped:
        logger.info(
            "Publishing %d MCP tool(s) after dropping %d duplicate bound name(s)",
            len(flattened),
            dropped,
        )
    return flattened


def _load_mcp_adapter_symbols() -> tuple[Any, Any] | None:
    """Load the adapter symbols needed for discovery, or fail closed."""
    try:
        from langchain_mcp_adapters.client import MultiServerMCPClient
        from langchain_mcp_adapters.tools import load_mcp_tools
    except ImportError:
        logger.warning("langchain-mcp-adapters not installed. Install it to enable MCP tools: pip install langchain-mcp-adapters")
        return None
    return MultiServerMCPClient, load_mcp_tools


@dataclass(frozen=True, slots=True)
class _RawServerDiscovery:
    tools: list[BaseTool]
    tool_interceptors: list[Any]


@dataclass(frozen=True, slots=True)
class _PreparedServerClient:
    server_name: str
    connection: dict[str, Any]
    client: Any
    tool_interceptors: list[Any]
    tool_name_prefix: bool
    session_init_timeout: float | None


@dataclass(frozen=True, slots=True)
class _PreparedServerDiscovery:
    config: ExtensionsConfig
    server_names: tuple[str, ...]
    connections: dict[str, dict[str, Any]]
    pool: MCPSessionPool
    bindings: dict[str, ServerBinding]
    ownership_domain: MCPPoolDomain
    connection_scope: MCPPoolDomain
    personal_user_id: str | None = None
    stdio_user_id: str | None = None


def _prepare_server_client(
    extensions_config: ExtensionsConfig,
    server_name: str,
    connection: dict[str, Any],
    *,
    client_cls: Any,
    initial_oauth_header: str | None,
    oauth_token_manager: OAuthTokenManager,
    connection_scope: MCPPoolDomain = "deployment",
    personal_user_id: str | None = None,
    verify_deployment: Callable[[], Awaitable[None]] | None = None,
) -> _PreparedServerClient:
    """Build the client/interceptors for one selected server."""
    server_cfg = extensions_config.mcp_servers.get(server_name)
    transport = connection.get("transport", "stdio")
    tool_name_prefix = server_cfg.tool_name_prefix if server_cfg is not None else True
    session_init_timeout = _resolve_session_init_timeout(server_cfg)
    server_view = extensions_config.model_copy(
        update={"mcp_servers": {server_name: extensions_config.mcp_servers[server_name]}},
    )

    async def allow_personal_call(name: str) -> bool:
        from deerflow.mcp.personal_access import require_current_personal_connection

        assert personal_user_id is not None
        await require_current_personal_connection(personal_user_id, name)
        return True

    async def allow_deployment_call(_name: str) -> bool:
        assert verify_deployment is not None
        await verify_deployment()
        return True

    tool_interceptors = build_mcp_tool_interceptors(
        server_view,
        connection_scope=connection_scope,
        verify_deployment_user_auth=verify_deployment is not None,
        oauth_builder=lambda config: build_oauth_tool_interceptor(
            config,
            token_manager=oauth_token_manager,
            allow_server=allow_personal_call if personal_user_id is not None else allow_deployment_call if verify_deployment is not None else None,
        ),
        resolver=resolve_variable,
        target_logger=logger,
    )
    if transport != "stdio" or personal_user_id is not None:

        async def verify_before_call(request: Any, handler: Any) -> Any:
            if personal_user_id is not None:
                await allow_personal_call(server_name)
            async with mcp_http_request_scope():
                return await handler(request)

        tool_interceptors.append(verify_before_call)
    if transport != "stdio":
        # Outermost, so it sees the result after every other interceptor.
        tool_interceptors = [_structured_only_text_interceptor, *tool_interceptors]
    if initial_oauth_header and transport in ("sse", "http"):
        # Case-insensitive write: a static header spelled 'authorization'
        # must be replaced, not joined on the wire by a second field.
        connection["headers"] = apply_header_overrides(
            connection.get("headers", {}),
            {"Authorization": initial_oauth_header},
        )

    if transport in ("sse", "http"):
        if personal_user_id is not None:
            guard_personal_http_connection(connection, personal_user_id, server_name)
        else:
            guard_mcp_http_connection(connection, verify_deployment)

    client = client_cls(
        {server_name: connection},
        tool_interceptors=tool_interceptors,
        tool_name_prefix=True,
    )
    return _PreparedServerClient(
        server_name=server_name,
        connection=connection,
        client=client,
        tool_interceptors=tool_interceptors,
        tool_name_prefix=tool_name_prefix,
        session_init_timeout=session_init_timeout,
    )


async def _list_verified_stdio_tools(
    prepared: _PreparedServerClient,
    load_mcp_tools_fn: Any,
    verify_request: Callable[[], Awaitable[None]],
) -> list[BaseTool]:
    from deerflow.mcp.cache import McpDiscoveryChanged

    denied = None
    async with prepared.client.session(prepared.server_name, auto_initialize=False) as session:

        class VerifiedToolListing:
            async def list_tools(self, *args, **kwargs):
                await verify_request()
                return await session.list_tools(*args, **kwargs)

        try:
            await verify_request()
            await session.initialize()
            # The stdio binding replaces these tool coroutines with pooled
            # calls. This SDK session owns only initialization and listing.
            return await load_mcp_tools_fn(
                VerifiedToolListing(),
                callbacks=prepared.client.callbacks,
                server_name=prepared.server_name,
                tool_interceptors=prepared.tool_interceptors,
                tool_name_prefix=prepared.tool_name_prefix,
            )
        except (McpDiscoveryChanged, ToolException) as exc:
            # Preserve the policy signal across the SDK's AnyIO task groups.
            denied = exc
    assert denied is not None
    raise denied


async def _discover_server_tools(
    prepared_client: _PreparedServerClient,
    *,
    load_mcp_tools_fn: Any,
    allow_server: Callable[[str], Awaitable[bool]] | None = None,
) -> tuple[str, _RawServerDiscovery | None]:
    """Run only the discovery await for one selected MCP server."""
    from deerflow.mcp.cache import McpDiscoveryChanged

    server_name = prepared_client.server_name
    connection = prepared_client.connection
    client = prepared_client.client

    if allow_server is not None and not await allow_server(server_name):
        return server_name, None

    async def verify_request() -> None:
        assert allow_server is not None
        if not await allow_server(server_name):
            raise ToolException("The selected personal MCP connection is no longer available")

    async def list_tools():
        if allow_server is not None and connection.get("transport", "stdio") == "stdio":
            return await _list_verified_stdio_tools(prepared_client, load_mcp_tools_fn, verify_request)
        if prepared_client.tool_name_prefix:
            return await client.get_tools(server_name=server_name)
        return await load_mcp_tools_fn(
            None,
            connection=connection,
            callbacks=client.callbacks,
            server_name=server_name,
            tool_interceptors=client.tool_interceptors,
            tool_name_prefix=False,
        )

    async def discover():
        discovery = list_tools()
        if prepared_client.session_init_timeout is not None:
            # Timeout tool discovery (subprocess spawn + initialize +
            # tools/list) so a hung stdio server cannot block agent
            # construction indefinitely. This runs per server so one slow
            # server does not prevent healthy siblings from contributing.
            try:
                return await asyncio.wait_for(discovery, timeout=prepared_client.session_init_timeout)
            except TimeoutError:
                logger.warning(
                    "Skipping MCP server '%s' after tool discovery timed out (%.1fs)",
                    server_name,
                    prepared_client.session_init_timeout,
                )
                return None
        return await discovery

    try:
        if allow_server is not None and connection.get("transport") in ("sse", "http"):
            async with mcp_http_request_scope(verify_request):
                server_tools = await discover()
        else:
            server_tools = await discover()
        if server_tools is None:
            return server_name, None
        return server_name, _RawServerDiscovery(
            tools=list(server_tools),
            tool_interceptors=prepared_client.tool_interceptors,
        )
    except (asyncio.CancelledError, StaleMCPBindingError, McpTaskConfigurationError, McpDiscoveryChanged):
        raise
    except Exception as e:
        # Never interpolate ``e`` nor attach its traceback: ``ExtensionsConfig``
        # resolves ``$VAR`` before validation, so a discovery error message can
        # embed a resolved-credential request URL. Keep the server name and the
        # exception type for diagnosis.
        logger.warning(
            "Skipping MCP server '%s' after tool discovery failed (%s)",
            server_name,
            type(e).__name__,
        )
        return server_name, None


def _wrap_discovered_server_tools(
    extensions_config: ExtensionsConfig,
    server_name: str,
    connection: dict[str, Any],
    raw_discovery: _RawServerDiscovery,
    *,
    tool_name_prefix: bool,
    session_init_timeout: float | None,
    pool: MCPSessionPool | None,
    binding: ServerBinding | None,
    ownership_domain: MCPPoolDomain,
    connection_scope: str,
    stdio_user_id: str | None = None,
) -> ServerDiscoveryResult:
    """Validate, tag, wrap, and task-configure one successful discovery.

    ``tool_name_prefix`` and ``session_init_timeout`` are supplied by the
    prepared client so discovery and wrapping share one derivation of the
    server config instead of two that can drift apart.
    """
    server_cfg = extensions_config.mcp_servers.get(server_name)
    transport = connection.get("transport", "stdio")
    current_server_tools: list[BaseTool] = []

    for tool in raw_discovery.tools:
        if not _VALID_MCP_TOOL_NAME.fullmatch(tool.name or ""):
            logger.warning(
                "Dropping MCP tool from server '%s' with invalid name %r: tool names must match %s. A name outside this charset cannot be bound as a function tool and could forge prompt structure when listed as a deferred tool.",
                server_name,
                tool.name,
                _VALID_MCP_TOOL_NAME.pattern,
            )
            continue
        tag_mcp_tool(tool, server_name=server_name, transport=transport)
        prefix = f"{server_name}_"
        original_name = tool.name[len(prefix) :] if tool_name_prefix and tool.name.startswith(prefix) else tool.name
        routing = resolve_effective_mcp_routing(server_cfg, original_name)
        if routing.get("mode") != "off":
            tag_mcp_routing(tool, routing)
        if transport == "stdio":
            _timeout = server_cfg.tool_call_timeout if server_cfg else None
            current_server_tools.append(
                _make_session_pool_tool(
                    tool,
                    server_name,
                    connection,
                    raw_discovery.tool_interceptors,
                    tool_call_timeout=_timeout,
                    session_init_timeout=session_init_timeout,
                    tool_name_prefix=tool_name_prefix,
                    ownership_domain=ownership_domain,
                    pool=pool,
                    binding=binding,
                    stdio_user_id=stdio_user_id if server_cfg and server_cfg.uses_user_scoped_stdio_auth else None,
                    stdio_user_auth_env_var=(server_cfg.user_auth.env_var if server_cfg and server_cfg.user_auth else None),
                )
            )
        else:
            if server_cfg and server_cfg.tool_call_timeout is not None:
                logger.warning(
                    "Ignoring tool_call_timeout for MCP server '%s' because transport '%s' is not stdio; configure HTTP/SSE transport-level timeouts instead.",
                    server_name,
                    transport,
                )
            current_server_tools.append(tool)

    if server_cfg is not None:
        current_server_tools = _configure_task_tools_for_server(
            current_server_tools,
            server_name=server_name,
            server_config=server_cfg,
            tool_name_prefix=tool_name_prefix,
            connection_scope=connection_scope,
        )

    # Grouped results are directly usable by the cache/adapters that consume
    # them, so sync invocation is patched inside each server's group.
    for tool in current_server_tools:
        if server_cfg is not None:
            from deerflow.approvals.policy import digest
            from deerflow.mcp.config_normalization import normalize_mcp_server_config

            tool.metadata = {
                **(tool.metadata or {}),
                "deerflow_approval_binding": digest({"scope": connection_scope, "server": server_name, "config": normalize_mcp_server_config(server_cfg)}),
            }
        if getattr(tool, "func", None) is None and getattr(tool, "coroutine", None) is not None:
            tool.func = make_sync_tool_wrapper(tool.coroutine, tool.name)

    result_pool = pool if transport == "stdio" else None
    result_binding = binding if transport == "stdio" else None
    return ServerDiscoveryResult(
        tools=tuple(current_server_tools),
        pool=result_pool,
        binding=result_binding,
    )


async def _resolve_discovery_config(
    extensions_config: ExtensionsConfig | None,
    personal_user_id: str | None,
    server_names: Collection[str] | None = None,
    *,
    finite_selection: bool = False,
) -> ExtensionsConfig:
    """Resolve and authorize config outside the public discovery error handler."""
    if extensions_config is None:
        # NOTE: We use ExtensionsConfig.from_file() instead of get_extensions_config()
        # to always read the latest configuration from disk. This ensures that changes
        # made through the Gateway API (which runs in a separate process) are immediately
        # reflected when initializing MCP tools. Callers that need to prove which
        # revision produced these tools pass the instance they snapshotted instead.
        extensions_config = ExtensionsConfig.from_file()

    if personal_user_id is None:
        if not finite_selection:
            validate_mcp_task_config_snapshot(extensions_config)
        return extensions_config

    from deerflow.mcp.personal_access import authorized_personal_config
    from deerflow.mcp.tasks.runtime import is_mcp_task_runtime_available
    from deerflow.mcp.user_config import load_user_mcp_config

    try:
        current = await asyncio.to_thread(load_user_mcp_config, personal_user_id)
    except (OSError, ValueError):
        # Validation errors can include credential-bearing input fields.
        raise McpTaskConfigurationError("Personal MCP configuration could not be reread") from None
    if current != extensions_config:
        raise McpTaskConfigurationError("Personal MCP configuration changed during discovery; retry the run")
    if server_names is not None:
        selected = {name: server for name, server in current.mcp_servers.items() if name in server_names and server.enabled}
        return await authorized_personal_config(personal_user_id, current.model_copy(update={"mcp_servers": selected}))

    current = await authorized_personal_config(personal_user_id, current)
    if any(server.task_toolsets for server in current.mcp_servers.values()) and not is_mcp_task_runtime_available():
        raise McpTaskConfigurationError("Personal MCP task toolsets require the platform's durable task runtime")
    return current


def _prepare_server_discovery(
    extensions_config: ExtensionsConfig,
    *,
    server_names: Collection[str] | None,
    personal_user_id: str | None,
    stdio_user_id: str | None,
    session_pool: MCPSessionPool | None,
) -> _PreparedServerDiscovery | None:
    """Build selected connections and capture bindings before discovery."""
    all_enabled = extensions_config.get_discoverable_mcp_servers()
    requested = set(all_enabled) if server_names is None else set(server_names) & set(all_enabled)
    selected_names = [name for name in all_enabled if name in requested]
    if not selected_names:
        # Distinguish "nothing is enabled" from "the caller's selection matched
        # nothing". Unknown or disabled names are dropped per the documented
        # selection contract, but that must not be reported as an empty config.
        if server_names is None:
            logger.info("No enabled MCP servers configured")
        else:
            logger.info(
                "No enabled MCP servers matched the requested selection: %s",
                sorted(set(server_names)),
            )
        return None

    selected_view = extensions_config.model_copy(
        update={"mcp_servers": {name: all_enabled[name] for name in selected_names}},
    )
    connections = build_servers_config(selected_view)
    attempted_names = list(selected_names)
    selected_names = [name for name in selected_names if name in connections]
    if not connections:
        logger.info("No valid MCP connections for selected servers: %s", sorted(attempted_names))
        return None

    for server_name, connection in list(connections.items()):
        server_config = extensions_config.mcp_servers[server_name]
        user_auth = server_config.user_auth
        if connection.get("transport", "stdio") != "stdio" or not server_config.uses_user_scoped_stdio_auth:
            continue
        credential = user_auth.users.get(stdio_user_id, "") if stdio_user_id is not None else ""
        if not user_auth.env_var or not credential:
            logger.info("Skipping MCP server '%s': no caller credential for discovery", server_name)
            del connections[server_name]
            continue
        environment = without_env_var(connection, user_auth.env_var)["env"]
        environment[user_auth.env_var] = credential
        connection["env"] = environment

    selected_names = [name for name in selected_names if name in connections]
    if not selected_names:
        return None
    pool = session_pool
    if pool is None:
        pool = get_session_pool()
    ownership_domain: MCPPoolDomain = "personal" if personal_user_id is not None else "deployment"
    server_bindings: dict[str, ServerBinding] = {}
    for server_name, server_connection in connections.items():
        if server_connection.get("transport", "stdio") == "stdio":
            server_config = extensions_config.mcp_servers[server_name]
            env_var = server_config.user_auth.env_var if server_config.uses_user_scoped_stdio_auth else None
            server_bindings[server_name] = pool.ensure_binding(
                server_name,
                stdio_binding_fingerprint(server_connection, env_var),
                domain=ownership_domain,
            )

    return _PreparedServerDiscovery(
        config=extensions_config,
        server_names=tuple(selected_names),
        connections=connections,
        pool=pool,
        bindings=server_bindings,
        ownership_domain=ownership_domain,
        connection_scope="personal" if personal_user_id is not None else "deployment",
        personal_user_id=personal_user_id,
        stdio_user_id=stdio_user_id,
    )


async def _discover_and_wrap_prepared(
    adapter_symbols: tuple[Any, Any],
    prepared: _PreparedServerDiscovery,
    *,
    finite_selection: bool = False,
    verify_selection: Callable[[], None] | None = None,
    live_deployment: bool = False,
) -> dict[str, ServerDiscoveryResult]:
    """Run the OAuth/discovery phase, then wrap successful results in order."""
    from deerflow.mcp.lifecycle import refresh_grant_tokens
    from deerflow.mcp.personal_access import authorized_personal_config, require_current_personal_connection
    from deerflow.utils.assembly_io import await_assembly_work, check_assembly_cancelled, has_assembly_cancellation

    client_cls, load_mcp_tools_fn = adapter_symbols
    extensions_config = prepared.config
    owner = prepared.personal_user_id
    if owner is not None:
        oauth_config = extensions_config
        if finite_selection:
            oauth_config = extensions_config.model_copy(update={"mcp_servers": {name: extensions_config.mcp_servers[name] for name in prepared.server_names}})
        oauth_token_manager = OAuthTokenManager.from_extensions_config(oauth_config, owner_user_id=owner, retain_rotations=True)
    elif finite_selection:
        oauth_token_manager = get_mcp_task_oauth_token_manager(extensions_config, selected=prepared.server_names, retain_rotations=True, live_deployment=live_deployment)
    else:
        oauth_token_manager = get_mcp_task_oauth_token_manager(extensions_config, retain_rotations=True, live_deployment=live_deployment)

    generations = refresh_grant_tokens(extensions_config) if live_deployment and owner is None else {}
    deployment_verifiers = {
        name: deployment_transport_verifier(name, extensions_config.mcp_servers[name], refresh_generation=generations.get(name))
        for name, connection in prepared.connections.items()
        if live_deployment and owner is None and connection.get("transport") in ("http", "sse")
    }

    async def allow_server(name: str) -> bool:
        check_assembly_cancelled()
        if verify_selection is not None:
            await asyncio.to_thread(verify_selection)
        if owner is not None:
            try:
                await require_current_personal_connection(owner, name, verify_selection=verify_selection)
            except ToolException:
                return False
        if name in deployment_verifiers:
            try:
                await deployment_verifiers[name]()
            except ToolException:
                return False
        check_assembly_cancelled()
        return True

    needs_verification = verify_selection is not None or owner is not None or has_assembly_cancellation() or bool(deployment_verifiers)
    # Only selected, valid connections reach this point. Selected-but-invalid
    # servers are intentionally not contacted for OAuth headers (F1 contract).
    initial_oauth_headers = await get_initial_oauth_headers(
        extensions_config,
        token_manager=oauth_token_manager,
        server_names=set(prepared.connections),
        **({"allow_server": allow_server} if needs_verification else {}),
    )

    prepared_clients = []
    for name in prepared.server_names:
        if not await allow_server(name):
            continue
        prepared_clients.append(
            _prepare_server_client(
                extensions_config,
                name,
                prepared.connections[name],
                client_cls=client_cls,
                initial_oauth_header=initial_oauth_headers.get(name),
                oauth_token_manager=oauth_token_manager,
                connection_scope=prepared.connection_scope,
                personal_user_id=owner,
                verify_deployment=deployment_verifiers.get(name),
            )
        )

    discovery_tasks = [
        asyncio.create_task(
            _discover_server_tools(
                prepared_client,
                load_mcp_tools_fn=load_mcp_tools_fn,
                allow_server=allow_server if needs_verification else None,
            )
        )
        for prepared_client in prepared_clients
    ]
    discovery = asyncio.gather(*discovery_tasks)
    try:
        pairs = await await_assembly_work(discovery)
    except BaseException:
        for task in discovery_tasks:
            task.cancel()
        await asyncio.gather(discovery, *discovery_tasks, return_exceptions=True)
        raise
    check_assembly_cancelled()
    raw_by_server = {server_name: raw for server_name, raw in pairs if raw is not None}
    prepared_by_server = {prepared_client.server_name: prepared_client for prepared_client in prepared_clients}

    groups: dict[str, ServerDiscoveryResult] = {}
    for server_name in prepared.server_names:
        raw_discovery = raw_by_server.get(server_name)
        if raw_discovery is None:
            continue
        prepared_client = prepared_by_server[server_name]
        wrapper_connection = prepared_client.connection
        server_config = extensions_config.mcp_servers.get(server_name)
        user_auth = server_config.user_auth if server_config is not None else None
        if prepared.stdio_user_id is not None and user_auth is not None and user_auth.enabled and user_auth.env_var:
            wrapper_connection = without_env_var(prepared_client.connection, user_auth.env_var)
        try:
            groups[server_name] = _wrap_discovered_server_tools(
                extensions_config,
                server_name,
                wrapper_connection,
                raw_discovery,
                tool_name_prefix=prepared_client.tool_name_prefix,
                session_init_timeout=prepared_client.session_init_timeout,
                pool=prepared.pool,
                binding=prepared.bindings.get(server_name),
                ownership_domain=prepared.ownership_domain,
                connection_scope=prepared.connection_scope,
                stdio_user_id=prepared.stdio_user_id,
            )
        except McpTaskConfigurationError as exc:
            if not finite_selection:
                raise
            logger.warning("Skipping invalid task toolset on MCP server %r (%s)", server_name, type(exc).__name__)

    if owner is not None and groups:
        discovered = extensions_config.model_copy(update={"mcp_servers": {name: extensions_config.mcp_servers[name] for name in groups}})
        authorized = await authorized_personal_config(owner, discovered)
        groups = {name: group for name, group in groups.items() if name in authorized.mcp_servers}
        if verify_selection is not None:
            await asyncio.to_thread(verify_selection)

    check_assembly_cancelled()
    logger.info(
        "Discovered %d tool(s) from %d MCP server(s)",
        sum(len(result.tools) for result in groups.values()),
        len(groups),
    )
    return groups


async def get_browser_mcp_tools(config: ExtensionsConfig, owner: str, selected: set[str] | None = None) -> list[BaseTool]:
    """Discover as the signed-in lead agent, without publishing to the shared cache."""
    import httpx
    from langchain_core.tools import ToolException

    from deerflow.approvals.policy import digest
    from deerflow.mcp.browser_oauth import browser_grant_fingerprint, get_browser_oauth_server, get_call_token, mcp_client_factory
    from deerflow.runtime.context_keys import MCP_BROWSER_USER_CONTEXT_KEY

    adapter = _load_mcp_adapter_symbols()
    if adapter is None:
        return []
    client_cls, load_tools = adapter
    redirect_hint = "Connect or reconnect this MCP server in Capability Center."

    async def discover(name: str, server: McpServerConfig) -> tuple[BaseTool, ...]:
        fingerprint = browser_grant_fingerprint(server)

        async def check_current():
            try:
                current = await asyncio.to_thread(get_browser_oauth_server, name)
            except Exception:
                raise ToolException("MCP credential policy is unavailable") from None
            if current is None or browser_grant_fingerprint(current) != fingerprint:
                raise ToolException(redirect_hint)
            return current

        try:
            await check_current()
            _, epoch = await get_call_token(name, server, owner)
        except ToolException:
            return ()

        class CurrentGrant(httpx.Auth):
            async def async_auth_flow(self, request):
                current = await check_current()
                token, _ = await get_call_token(name, current, owner, expected_epoch=epoch)
                await check_current()
                request.headers["Authorization"] = f"Bearer {token}"
                response = yield request
                if response.status_code == 401:
                    # Do not replay remote calls. A later request can use the rotated token.
                    await get_call_token(name, current, owner, expected_epoch=epoch, rejected_token=token)

        async def require_current_grant(request, handler):
            runtime = getattr(request, "runtime", None)
            context = getattr(runtime, "context", None)
            if not isinstance(context, Mapping) or context.get(MCP_BROWSER_USER_CONTEXT_KEY) != owner:
                raise ToolException(redirect_hint)
            current = await check_current()
            await get_call_token(name, current, owner, expected_epoch=epoch)
            return await handler(request)

        connection = build_server_params(name, server)
        connection.update(auth=CurrentGrant(), httpx_client_factory=mcp_client_factory(server))
        view = config.model_copy(update={"mcp_servers": {name: server}})
        interceptors = [
            _structured_only_text_interceptor,
            require_current_grant,
            *build_mcp_tool_interceptors(view, connection_scope="personal"),
        ]
        client = client_cls({name: connection}, tool_interceptors=interceptors, tool_name_prefix=True)
        prepared = _PreparedServerClient(name, connection, client, interceptors, server.tool_name_prefix, _resolve_session_init_timeout(server))
        _, raw = await _discover_server_tools(prepared, load_mcp_tools_fn=load_tools)
        if raw is None:
            return ()
        tools = _wrap_discovered_server_tools(
            config,
            name,
            connection,
            raw,
            tool_name_prefix=server.tool_name_prefix,
            session_init_timeout=prepared.session_init_timeout,
            pool=None,
            binding=None,
            ownership_domain="deployment",
            connection_scope="deployment",
        ).tools
        for tool in tools:
            metadata = tool.metadata or {}
            tool.metadata = {**metadata, "deerflow_approval_binding": digest([metadata.get("deerflow_approval_binding"), owner, epoch])}
        return tools

    async def discover_safely(name, server):
        try:
            return await discover(name, server)
        except Exception as exc:
            logger.warning("Skipping browser MCP discovery for '%s' (%s)", name, type(exc).__name__)
            return ()

    groups = await asyncio.gather(*(discover_safely(name, server) for name, server in config.get_enabled_mcp_servers().items() if server.uses_browser_oauth and (selected is None or name in selected)))
    return [tool for group in groups for tool in group]


async def get_mcp_tools_by_server(
    extensions_config: ExtensionsConfig | None = None,
    *,
    server_names: Collection[str] | None = None,
    personal_user_id: str | None = None,
    stdio_user_id: str | None = None,
    session_pool: MCPSessionPool | None = None,
    finite_selection: bool = False,
    verify_selection: Callable[[], None] | None = None,
) -> dict[str, ServerDiscoveryResult]:
    """Discover selected enabled MCP servers independently.

    Args:
        extensions_config: Optional pre-loaded config. ``None`` reads the latest
            revision from disk; callers that must prove which revision produced
            the tools pass the exact snapshotted instance.
        server_names: Restrict discovery to these server names. Names that are
            unknown or currently disabled are ignored, because a cache caller's
            selection can legitimately lag the latest config; an effective
            selection of nothing returns ``{}`` without contacting any server.
            ``None`` selects every enabled server.
        personal_user_id: When set, the caller's personal MCP configuration is
            authorized and used instead of the deployment configuration.
        session_pool: Optional session pool captured by the caller. Cache
            initializers pass the exact pool their generation owns so a
            superseded claim cannot install bindings into a replacement pool;
            ``None`` resolves the current singleton.

        finite_selection: Keep failures in an individual server's task
            configuration from disabling other selected servers.
        verify_selection: Recheck the current selection after awaited MCP
            preparation phases, before starting discovery.

    Returns:
        One entry per server whose discovery succeeded, keyed by server name.
        A server whose discovery failed or timed out is **absent**; a server
        that succeeded with zero tools is **present** with ``tools=()``.
    """
    adapter_symbols = _load_mcp_adapter_symbols()
    if adapter_symbols is None:
        return {}

    live_deployment = extensions_config is None or verify_selection is not None
    extensions_config = await _resolve_discovery_config(extensions_config, personal_user_id, server_names, finite_selection=finite_selection)
    if finite_selection and personal_user_id is None:
        _, frozen_servers = frozen_task_server_conflicts(extensions_config)
        if frozen_servers:
            candidates = extensions_config.mcp_servers if server_names is None else server_names
            server_names = [name for name in candidates if name not in frozen_servers]
    if verify_selection is not None:
        await asyncio.to_thread(verify_selection)
    prepared = _prepare_server_discovery(
        extensions_config,
        server_names=server_names,
        personal_user_id=personal_user_id,
        stdio_user_id=stdio_user_id,
        session_pool=session_pool,
    )
    if prepared is None:
        return {}
    return await _discover_and_wrap_prepared(adapter_symbols, prepared, finite_selection=finite_selection, verify_selection=verify_selection, live_deployment=live_deployment)


async def get_user_scoped_stdio_mcp_tools(
    extensions_config: ExtensionsConfig,
    user_id: str,
    selected: set[str] | None = None,
    discovery_status: dict[str, bool] | None = None,
) -> list[BaseTool]:
    """Discover deployment stdio servers whose credentials belong to one user."""
    server_names = [name for name, server in extensions_config.get_discoverable_mcp_servers().items() if server.uses_user_scoped_stdio_auth and (selected is None or name in selected)]
    if not server_names:
        if discovery_status is not None:
            discovery_status["complete"] = True
        return []
    expected_names = [name for name in server_names if extensions_config.mcp_servers[name].user_auth.users.get(user_id, "")]
    groups = await get_mcp_tools_by_server(
        extensions_config,
        server_names=expected_names,
        stdio_user_id=user_id,
    )
    if discovery_status is not None:
        discovery_status["complete"] = set(groups) == set(expected_names)
    return _flatten_server_tool_groups(server_names, groups)


async def get_mcp_tools(
    extensions_config: ExtensionsConfig | None = None,
    *,
    personal_user_id: str | None = None,
    stdio_user_id: str | None = None,
    session_pool: MCPSessionPool | None = None,
) -> list[BaseTool]:
    """Get all tools from enabled MCP servers.

    Config resolution, personal authorization, connection construction, and
    binding capture stay outside the broad discovery-phase handler so they keep
    the base API's exception semantics. Only OAuth/discovery/wrapping is
    softened by that handler.

    Args:
        extensions_config: Optional pre-loaded config. ``None`` reads the latest
            revision from disk, so Gateway API edits are picked up without a
            restart. Callers that must prove which revision produced these tools
            (the cache initializer) pass the exact instance they snapshotted.
        personal_user_id: When set, that user's authorized personal MCP
            configuration is discovered instead of the deployment one.
        session_pool: Optional session pool pinned by the caller. Cache
            initializers pass the exact pool their initialization generation
            owns, so a superseded claim cannot install bindings into a
            replacement pool; ``None`` resolves the current singleton.

    Returns:
        Wrapped tools from every enabled server, in enabled-server declaration
        order. Returns an empty list when the adapter is unavailable or when a
        discovery-phase failure is caught by the handler described above.
    """
    adapter_symbols = _load_mcp_adapter_symbols()
    if adapter_symbols is None:
        return []

    extensions_config = await _resolve_discovery_config(extensions_config, personal_user_id)
    prepared = _prepare_server_discovery(
        extensions_config,
        server_names=None,
        personal_user_id=personal_user_id,
        stdio_user_id=stdio_user_id,
        session_pool=session_pool,
    )
    if prepared is None:
        return []

    try:
        groups = await _discover_and_wrap_prepared(adapter_symbols, prepared)
        return _flatten_server_tool_groups(extensions_config.get_enabled_mcp_servers(), groups)
    except (McpTaskConfigurationError, StaleMCPBindingError):
        raise
    except Exception as e:
        # Only the exception type is logged: the message/traceback can carry a
        # resolved-credential request URL (see ``_discover_server_tools``).
        logger.error("Failed to load MCP tools (%s)", type(e).__name__)
        return []
