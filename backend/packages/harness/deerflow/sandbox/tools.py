import asyncio
import io
import json
import logging
import ntpath
import os
import posixpath
import re
import shlex
import string
from collections.abc import AsyncIterator, Callable, Iterator, MutableMapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache, partial
from itertools import islice, pairwise
from pathlib import Path
from typing import Annotated, Self

from langchain.tools import tool
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, ValidationError, model_validator, with_config
from pydantic.json_schema import SkipJsonSchema
from typing_extensions import TypedDict

from deerflow.agents.middlewares.tool_result_meta import TOOL_META_KEY
from deerflow.agents.thread_state import ThreadDataState
from deerflow.authz.sandbox_authz import (
    authorize_sandbox_execution,
    authorize_sandbox_execution_async,
    safe_app_config,
    safe_app_config_async,
)
from deerflow.config import get_app_config
from deerflow.config.paths import VIRTUAL_PATH_PREFIX, SkillSandboxScope, thread_id_from_directory
from deerflow.constants import DEFAULT_SKILLS_CONTAINER_PATH, READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE, WRITE_ELISION_PLACEHOLDER_TEMPLATE
from deerflow.runtime.secret_context import read_active_secrets
from deerflow.runtime.user_context import resolve_runtime_owner, resolve_runtime_user_id, runtime_authorization_context
from deerflow.sandbox.command_scope import command_owner
from deerflow.sandbox.exceptions import (
    SandboxAuthorizationError,
    SandboxCapacityExceededError,
    SandboxError,
    SandboxFileNotFoundError,
    SandboxNotFoundError,
    SandboxPermissionError,
    SandboxRuntimeError,
)
from deerflow.sandbox.file_operation_lock import get_file_operation_lock
from deerflow.sandbox.identity import sandbox_thread_id
from deerflow.sandbox.lease import (
    can_reuse_cached_sandbox,
    can_reuse_cached_sandbox_async,
    get_sandbox_lease_manager,
    graph_instance_lease_owner,
    instance_lease_owner,
    run_sync_lifecycle_operation,
    sandbox_command_scope,
    sandbox_lease_owner,
    sandbox_tool_owner,
)
from deerflow.sandbox.local.local_sandbox import LocalSandbox, escape_powershell_path
from deerflow.sandbox.overwrite import unwrap_sandbox
from deerflow.sandbox.path_patterns import PATH_START_BOUNDARY, build_output_mask_pattern, normalize_mask_tail, replace_output_path_matches
from deerflow.sandbox.prewarm import claim_sandbox_prewarm
from deerflow.sandbox.read_failure import ReadFailureText
from deerflow.sandbox.read_file_contract import (
    READ_FILE_EMPTY,
    READ_FILE_INVALID_END_LINE,
    READ_FILE_INVALID_RANGE,
    READ_FILE_INVALID_START_LINE,
    READ_FILE_NO_CONTENT_RESULTS,
    READ_FILE_NUMBERED_MAX_LINES,
    READ_FILE_START_LINE_EXCEEDS,
    READ_FILE_TRUNCATION_PREFIX,
)
from deerflow.sandbox.recovery import SandboxInstanceRef, supports_instance_recovery
from deerflow.sandbox.sandbox import CommandOutput, Sandbox
from deerflow.sandbox.sandbox_provider import SandboxProvider, get_initialized_sandbox_provider, get_sandbox_provider
from deerflow.sandbox.search import GrepCoverage, GrepMatch, normalize_sandbox_path
from deerflow.sandbox.security import LOCAL_HOST_BASH_DISABLED_MESSAGE
from deerflow.sandbox.skill_view import DEFERRED_SKILL_VIEW_KEY, DeferredSkillView
from deerflow.tools.types import Runtime
from deerflow.utils.file_io import await_drained
from deerflow.utils.host_paths import windows_incompatible_segment
from deerflow.utils.messages import is_real_user_message

logger = logging.getLogger(__name__)

# The async wrapper admits the operation before dispatching its sync body.
# Pin that exact client so execution and its cancellation signal share a generation.
_ADMITTED_SANDBOX: ContextVar[tuple[Runtime, Sandbox] | None] = ContextVar("admitted_tool_sandbox", default=None)


_EXPIRED_SANDBOX_GRANT = object()


@dataclass
class _SandboxGrant:
    """Share a live decision across read-before-write and the tool's worker thread."""

    runtime: object
    owner: str | None


_SANDBOX_GRANT: ContextVar[_SandboxGrant | None] = ContextVar("deerflow_sandbox_grant", default=None)

_ABSOLUTE_PATH_PATTERN = re.compile(r"(?<![:\w])(?<!:/)/(?:[^\s\"'`;&|<>()]+)")
# ``$NAME/...`` expands to a host path at runtime (``$HOME/.ssh/id_rsa``), but
# the absolute-path regex skips a ``/`` that follows a word character, so the
# bare-name form needs its own scan. Positional ``$1/etc/passwd`` slips the
# same way, and ``bash -c`` gets no positionals, so it expands to ``/etc/passwd``.
# ``${NAME}/``, ``~/`` and special parameters (``$@/``, ``$?/``) already surface
# through the absolute-path regex because ``}``, ``~``, ``@`` and ``?`` are not
# word chars. The remainder is captured in a lookahead so a skipped prefix does
# not hide a later one (``$1/$2/etc/passwd``).
# The one structural exemption is a ``$`` inside the single-quoted inline
# program of an awk-family command (``awk '{print $NF/2}'``): bash expands
# nothing there and awk reads ``$NAME`` as a field reference. See
# ``_awk_program_field_spans`` for what keeps that exemption narrow.
_SHELL_VARIABLE_PATH_PATTERN = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*|[0-9])/(?=([^\s\"'`;&|<>()]*))")
# ``~name/`` expands to that user's home (``~root/.ssh/id_rsa``) and slips the
# absolute-path regex for the same reason. Tilde expansion only applies at the
# start of a word or after ``=``/``:``, so ``HEAD~1/`` stays out of scope.
_NAMED_TILDE_PATH_PATTERN = re.compile(r"(?<![^\s=:;&|<>()\"'`])~[A-Za-z0-9._-]+/[^\s\"'`;&|<>()]*")
# ``PWD`` written anywhere except as a ``$PWD`` expansion (``PWD=/``,
# ``read PWD``, ``for PWD in``) may rebind it away from the workspace.
_PWD_REBIND_PATTERN = re.compile(r"(?<!\$)\bPWD\b")
# ``CDPATH`` makes a relative ``cd docs`` land outside the workspace without any
# absolute path in the command.
_CDPATH_PATTERN = re.compile(r"\bCDPATH\b")
# A ``{...}`` block holding a single identifier-like placeholder (e.g. ``{id}``
# in a REST template or ``{port}`` in an f-string). Bash brace expansion such as
# ``{passwd,shadow}`` or ``{,.bak}`` does NOT match (commas/dots/empty inner).
_IDENTIFIER_BRACE_BLOCK_PATTERN = re.compile(r"\{([^{}]*)\}")
_IDENTIFIER_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FILE_URL_PATTERN = re.compile(r"\bfile://\S+", re.IGNORECASE)
_URL_WITH_SCHEME_PATTERN = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_URL_IN_COMMAND_PATTERN = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s\"'`;&|<>()]+", re.IGNORECASE)
_DOTDOT_PATH_SEGMENT_PATTERN = re.compile(r"(?:^|[/\\=])\.\.(?:$|[/\\])")
_LOCAL_BASH_PATH_RECOVERY_GUIDANCE = "For environment questions, use command-only probes such as uname; otherwise use an allowed virtual path. Do not repeat the rejected path."
_LOCAL_BASH_SYSTEM_PATH_PREFIXES = (
    "/bin/",
    "/usr/bin/",
    "/usr/sbin/",
    "/sbin/",
    "/opt/homebrew/bin/",
    "/dev/",
)

_DEFAULT_SKILLS_CONTAINER_PATH = DEFAULT_SKILLS_CONTAINER_PATH
_ACP_WORKSPACE_VIRTUAL_PATH = "/mnt/acp-workspace"
_DEFAULT_GLOB_MAX_RESULTS = 200
_MAX_GLOB_MAX_RESULTS = 1000
_DEFAULT_GREP_MAX_RESULTS = 100
_MAX_GREP_MAX_RESULTS = 500
_DEFAULT_WRITE_FILE_ERROR_MAX_CHARS = 2000

# A provider that does not mark failed reads (an out-of-tree provider or a test
# double) keeps the older check: a remote ``read_file`` result starting with
# this text is treated as a failed read, reported as an error result and refused
# instead of written back. Shipped providers that report failures as text wrap
# them in ReadFailureText and set ``marks_read_failures``.
_READ_ERROR_PREFIX = "Error:"

# Maximum bytes accepted in a single non-append write_file call (issue #3189).
# Oversized single-shot writes correlate with LLM streaming chunk-gap timeouts
# because the tool-call JSON payload (which the model must emit as one
# continuous stream) grows past the safe window. 80 KB ≈ 20K tokens, a
# comfortable headroom under the factory-default 240s stream_chunk_timeout.
# Deployments can override via env var DEERFLOW_WRITE_FILE_MAX_BYTES; set to
# 0 (or negative) to disable the guard entirely.
_WRITE_FILE_CONTENT_MAX_BYTES = 80 * 1024
_WRITE_FILE_MAX_BYTES_ENV = "DEERFLOW_WRITE_FILE_MAX_BYTES"
_LOCAL_BASH_CWD_COMMANDS = {"cd", "pushd"}
_LOCAL_BASH_COMMAND_WRAPPERS = {"command", "builtin"}
_LOCAL_BASH_COMMAND_PREFIX_KEYWORDS = {"!", "{", "case", "do", "elif", "else", "for", "if", "select", "then", "time", "until", "while"}
_LOCAL_BASH_COMMAND_END_KEYWORDS = {"}", "done", "esac", "fi"}
_LOCAL_BASH_ROOT_PATH_COMMANDS = {
    "awk",
    "cat",
    "cp",
    "du",
    "find",
    "grep",
    "head",
    "less",
    "ln",
    "ls",
    "more",
    "mv",
    "rm",
    "sed",
    "tail",
    "tar",
}
_SHELL_COMMAND_SEPARATORS = {";", "&&", "||", "|", "|&", "&", "(", ")"}
_SHELL_REDIRECTION_OPERATORS = {
    "<",
    ">",
    "<<",
    ">>",
    "<<<",
    "<>",
    ">&",
    "<&",
    "&>",
    "&>>",
    ">|",
}


def _get_skills_container_path() -> str:
    """Get the skills container path from config, with fallback to default.

    Result is cached after the first successful config load.  If config loading
    fails the default is returned *without* caching so that a later call can
    pick up the real value once the config is available.
    """
    cached = getattr(_get_skills_container_path, "_cached", None)
    if cached is not None:
        return cached
    try:
        from deerflow.config import get_app_config

        value = get_app_config().skills.container_path
        _get_skills_container_path._cached = value  # type: ignore[attr-defined]
        return value
    except Exception:
        return _DEFAULT_SKILLS_CONTAINER_PATH


def _get_skills_host_path() -> str | None:
    """Get the skills host filesystem path from config.

    Returns None if the skills directory does not exist or config cannot be
    loaded.  Only successful lookups are cached; failures are retried on the
    next call so that a transiently unavailable skills directory does not
    permanently disable skills access.
    """
    cached = getattr(_get_skills_host_path, "_cached", None)
    if cached is not None:
        return cached
    try:
        from deerflow.config import get_app_config

        config = get_app_config()
        skills_path = config.skills.get_skills_path()
        if skills_path.exists():
            value = str(skills_path)
            _get_skills_host_path._cached = value  # type: ignore[attr-defined]
            return value
    except Exception:
        pass
    return None


def _is_skills_path(path: str) -> bool:
    """Check if a path is under the skills container path."""
    skills_prefix = _get_skills_container_path()
    return path == skills_prefix or path.startswith(f"{skills_prefix}/")


def _extract_skill_name_from_skills_path(path: str) -> str | None:
    """Extract a skill name from a virtual skills path.

    /mnt/skills/public/bootstrap/SKILL.md → "bootstrap"
    /mnt/skills/custom/my-skill/SKILL.md → "my-skill"
    /mnt/skills/legacy/my-skill/references/... → "my-skill"
    /mnt/skills/integrations/lark-cli/lark-doc/SKILL.md → "lark-doc"
    /mnt/skills/public/bootstrap/ → "bootstrap"
    Returns None if the path doesn't contain a recognizable skill name pattern.
    """
    skills_prefix = normalize_sandbox_path(_get_skills_container_path())
    normalized = normalize_sandbox_path(path)
    if not (normalized == skills_prefix or normalized.startswith(f"{skills_prefix}/")):
        return None
    # Strip the skills prefix, e.g. "/mnt/skills/"
    relative = normalized[len(skills_prefix) :].lstrip("/")
    if not relative:
        return None
    # Expected patterns: "public/<name>/...", "custom/<name>/...",
    # "legacy/<name>/...", "integrations/<provider>/<name>/..."
    # or "<name>/..." (direct skill access). Empty segments are dropped so a
    # directory entry ("public/", as `ls` emits for dirs) is still recognized as
    # a category root rather than yielding an empty skill name.
    parts = [part for part in relative.split("/") if part]
    if len(parts) >= 2 and parts[0] in ("public", "custom", "legacy"):
        return parts[1]
    if len(parts) >= 3 and parts[0] == "integrations":
        return parts[2]
    if len(parts) == 1 and parts[0] in ("public", "custom", "legacy", "integrations"):
        # Category root like /mnt/skills/custom — not a skill path.
        return None
    if len(parts) == 2 and parts[0] == "integrations":
        # Provider root like /mnt/skills/integrations/lark-cli.
        return None
    if len(parts) >= 1:
        # Direct path like /mnt/skills/my-skill/SKILL.md
        return parts[0]
    return None


def _is_disabled_skill_path(path: str, *, user_id: str | None = None) -> bool:
    """Check if a path belongs to a disabled skill.

    PUBLIC skill enabled state is read from the global
    ``extensions_config.json``.  CUSTOM / LEGACY skill enabled state is
    read from the per-user ``_skill_states.json`` so that two users with
    same-named custom skills can toggle independently.

    Returns False for non-skills paths or paths whose skill is enabled.
    """
    skill_name = _extract_skill_name_from_skills_path(path)
    if skill_name is None:
        return False
    try:
        from deerflow.runtime.user_context import get_effective_user_id
        from deerflow.skills.storage import get_or_new_user_skill_storage

        # Determine the category from the path
        skills_prefix = normalize_sandbox_path(_get_skills_container_path())
        relative = normalize_sandbox_path(path)[len(skills_prefix) :].lstrip("/")
        if relative.startswith("public/"):
            category = "public"
        elif relative.startswith("custom/"):
            category = "custom"
        elif relative.startswith("legacy/"):
            category = "legacy"
        elif relative.startswith("integrations/"):
            category = "integrations"
        else:
            # Try to infer from storage
            effective_uid = user_id or get_effective_user_id()
            storage = get_or_new_user_skill_storage(effective_uid)
            all_skills = storage.load_skills(enabled_only=False)
            matching = next((s for s in all_skills if s.name == skill_name), None)
            if matching is None:
                return False  # Skill doesn't exist, not a disabled skill path
            category = matching.category.value

        if category == "public":
            from deerflow.config.extensions_config import ExtensionsConfig

            ext_config = ExtensionsConfig.from_file()
            return not ext_config.is_skill_enabled(skill_name, category)
        else:
            # CUSTOM / LEGACY: use per-user state
            effective_uid = user_id or get_effective_user_id()
            storage = get_or_new_user_skill_storage(effective_uid)
            return not storage.get_skill_enabled_state(skill_name)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        # Access-control check must fail closed: when we can't determine the
        # enabled state (corrupt _skill_states.json, mid-write race, missing
        # config), refuse access rather than silently serving a disabled
        # skill's files. See review feedback on PR #3889.
        logger.warning("Failed to determine enabled state, denying access: %s", exc)
        return True


def _drop_disabled_skill_paths(paths: list[str], *, user_id: str | None = None, sandbox: Sandbox | None = None) -> list[str]:
    """Filter out paths that belong to a disabled skill.

    ``_is_disabled_skill_path`` gates the *requested* path, which is enough for
    ``read_file`` but not for the tools that descend: ``ls``, ``glob`` and
    ``grep`` return paths other than the one they were given, so a root anywhere
    above a disabled skill still surfaces its files.  This applies the same check
    to the results.

    Providers that back ``VIRTUAL_PATH_PREFIX`` with another directory report
    those results virtually, while the enabled-state check compares against
    ``skills.container_path`` in the provider-internal spelling. Passing the
    sandbox lets each path be mapped back before extraction, so a result
    cannot dodge the check by using the virtual alias.

    The enabled-state lookup re-reads ``extensions_config.json`` (or the per-user
    skill state) on every call, so the verdict is memoized per skill — a 100-match
    grep must not become 100 config reads.
    """
    skills_prefix = normalize_sandbox_path(_get_skills_container_path())
    verdicts: dict[tuple[str, str], bool] = {}
    kept: list[str] = []
    for path in paths:
        skill_path = path
        skill_name = _extract_skill_name_from_skills_path(skill_path)
        if skill_name is None and sandbox is not None:
            try:
                skill_path = sandbox.resolve_access_control_path(path)
            except (OSError, ValueError):
                skill_path = path
            skill_name = _extract_skill_name_from_skills_path(skill_path)
        if skill_name is None:
            kept.append(path)
            continue
        # Leading segment (the category, or the skill itself in the direct
        # layout) plus the name identifies the skill the same way
        # _is_disabled_skill_path does, so paths sharing a key share a verdict.
        # Both sides of the slice must be normalized, as the enabled-state check
        # normalizes: an un-normalized spelling (``/mnt//skills/...``) would
        # otherwise yield a bogus category and share a cached verdict between a
        # public and a custom skill with the same name.
        relative = normalize_sandbox_path(skill_path)[len(skills_prefix) :].lstrip("/")
        category = relative.split("/")[0]
        key = (category, skill_name)
        if key not in verdicts:
            verdicts[key] = _is_disabled_skill_path(skill_path, user_id=user_id)
        if not verdicts[key]:
            kept.append(path)
    return kept


def _resolve_skills_path(path: str) -> str:
    """Resolve a virtual skills path to a host filesystem path.

    WARNING: For per-user custom skills (``/mnt/skills/custom/...``), this
    function uses ``get_effective_user_id()`` from the contextvar, which may
    differ from the sandbox PathMapping's user_id (set during acquire via
    ``resolve_runtime_user_id``). In local sandbox mode, skills paths should
    be resolved by the sandbox's PathMapping instead of this function. This
    function is retained for output masking (``mask_local_paths_in_output``)
    and non-sandbox code paths.

    Args:
        path: Virtual skills path (e.g. /mnt/skills/public/bootstrap/SKILL.md)

    Returns:
        Resolved host path.

    Raises:
        FileNotFoundError: If skills directory is not configured or doesn't exist.
    """
    skills_container = _get_skills_container_path()
    skills_host = _get_skills_host_path()
    if skills_host is None:
        raise FileNotFoundError(f"Skills directory not available for path: {path}")

    if path == skills_container:
        return skills_host

    relative = path[len(skills_container) :].lstrip("/")

    # Per-user custom and globally managed integration skills.
    # ``skill_manage_tool`` writes custom skills to the per-user directory,
    # and ``LocalSandboxProvider._build_thread_path_mappings`` mounts
    # ``/mnt/skills/custom`` to that same per-user dir.  Without this
    # branch, ``_resolve_skills_path("/mnt/skills/custom")`` would map to
    # the global ``{skills_host}/custom/`` which is the repository-level
    # ``skills/custom/`` — an entirely different directory that may be
    # empty or contain legacy skills only.
    if relative == "custom" or relative.startswith("custom/"):
        from deerflow.config.paths import get_paths
        from deerflow.runtime.user_context import get_effective_user_id

        user_id = get_effective_user_id()
        paths = get_paths()
        user_custom_dir = paths.user_custom_skills_dir(user_id)
        custom_relative = relative[len("custom") :].lstrip("/")
        if custom_relative:
            return str(user_custom_dir / custom_relative)
        return str(user_custom_dir)

    if relative == "integrations" or relative.startswith("integrations/"):
        from deerflow.config.paths import get_paths

        paths = get_paths()
        integrations_dir = paths.integration_skills_dir()
        integrations_relative = relative[len("integrations") :].lstrip("/")
        if not integrations_relative:
            return str(integrations_dir)
        # Defense-in-depth: even though _reject_path_traversal runs upstream for
        # sandbox callers, confirm the resolved path stays within the global
        # integration dir so a lexical ``../`` cannot escape it here.
        resolved = (integrations_dir / integrations_relative).resolve()
        if not resolved.is_relative_to(integrations_dir.resolve()):
            raise PermissionError("Access denied: path traversal detected")
        return str(integrations_dir / integrations_relative)

    return _join_path_preserving_style(skills_host, relative)


def _is_acp_workspace_path(path: str) -> bool:
    """Check if a path is under the ACP workspace virtual path."""
    return path == _ACP_WORKSPACE_VIRTUAL_PATH or path.startswith(f"{_ACP_WORKSPACE_VIRTUAL_PATH}/")


def _get_custom_mounts():
    """Get custom volume mounts from sandbox config.

    Result is cached after the first successful config load.  If config loading
    fails an empty list is returned *without* caching so that a later call can
    pick up the real value once the config is available.
    """
    cached = getattr(_get_custom_mounts, "_cached", None)
    if cached is not None:
        return cached
    try:
        from pathlib import Path

        from deerflow.config import get_app_config

        config = get_app_config()
        mounts = []
        if config.sandbox and config.sandbox.mounts:
            # Only include mounts whose host_path exists, consistent with
            # LocalSandboxProvider._setup_path_mappings() which also filters
            # by host_path.exists().
            mounts = [m for m in config.sandbox.mounts if Path(m.host_path).exists()]
        _get_custom_mounts._cached = mounts  # type: ignore[attr-defined]
        return mounts
    except Exception:
        # If config loading fails, return an empty list without caching so that
        # a later call can retry once the config is available.
        return []


def _is_custom_mount_path(path: str) -> bool:
    """Check if path is under a custom mount container_path."""
    for mount in _get_custom_mounts():
        if path == mount.container_path or path.startswith(f"{mount.container_path}/"):
            return True
    return False


def _get_custom_mount_for_path(path: str):
    """Get the mount config matching this path (longest prefix first)."""
    best = None
    for mount in _get_custom_mounts():
        if path == mount.container_path or path.startswith(f"{mount.container_path}/"):
            if best is None or len(mount.container_path) > len(best.container_path):
                best = mount
    return best


def _is_reserved_custom_mount_container_path(container_path: str) -> bool:
    """Return True when *container_path* overlaps a framework-reserved virtual root."""
    normalized = _normalize_virtual_posix_path(container_path)
    if normalized == VIRTUAL_PATH_PREFIX or normalized.startswith(f"{VIRTUAL_PATH_PREFIX}/"):
        return True
    return _is_skills_path(normalized) or _is_acp_workspace_path(normalized)


def _get_configured_custom_mounts():
    """Return configured custom mounts without requiring local host existence.

    Used for remote sandboxes (for example Docker DooD) where ``host_path``
    exists on the remote daemon host rather than inside the gateway process.
    """
    try:
        from deerflow.config import get_app_config

        config = get_app_config()
        if not config.sandbox or not config.sandbox.mounts:
            return []
        mounts = []
        for mount in config.sandbox.mounts:
            container_path = mount.container_path.rstrip("/")
            if not container_path or not container_path.startswith("/"):
                continue
            if _is_reserved_custom_mount_container_path(container_path):
                continue
            mounts.append(mount)
        return mounts
    except Exception:
        return []


def _match_custom_mount(path: str, mounts):
    """Return the longest-prefix mount matching *path* (excluding reserved roots)."""
    normalized = _normalize_virtual_posix_path(path)
    if _is_reserved_custom_mount_container_path(normalized):
        return None
    best = None
    best_len = -1
    for mount in mounts:
        container_path = mount.container_path.rstrip("/")
        if not container_path or not container_path.startswith("/"):
            continue
        if _is_reserved_custom_mount_container_path(container_path):
            continue
        if normalized == container_path or normalized.startswith(f"{container_path}/"):
            if len(container_path) > best_len:
                best = mount
                best_len = len(container_path)
    return best


def get_custom_mount_for_virtual_path(path: str, *, require_host_exists: bool = True):
    """Match *path* against custom mounts after rejecting traversal and reserved prefixes."""
    _reject_path_traversal(path)
    mount = _match_custom_mount(path, _get_custom_mounts())
    if mount is not None or require_host_exists:
        return mount
    return _match_custom_mount(path, _get_configured_custom_mounts())


def is_custom_mount_virtual_path(path: str, *, require_host_exists: bool = True) -> bool:
    """Return True if *path* is safely inside a configured custom mount."""
    try:
        return get_custom_mount_for_virtual_path(path, require_host_exists=require_host_exists) is not None
    except PermissionError:
        return False


def resolve_and_validate_custom_mount_path(path: str) -> str:
    """Resolve a configured custom-mount virtual path and verify host-root containment."""
    _reject_path_traversal(path)
    normalized = _normalize_virtual_posix_path(path)
    mount = _match_custom_mount(normalized, _get_custom_mounts())
    if mount is None:
        raise PermissionError("Access denied: path is not under a configured custom mount")
    host_path = Path(mount.host_path)
    if not host_path.is_absolute():
        raise PermissionError("Access denied: custom mount host path must be absolute")
    container_root = mount.container_path.rstrip("/")
    host_root = host_path.resolve()
    if normalized == container_root:
        relative = ""
    elif normalized.startswith(f"{container_root}/"):
        relative = normalized[len(container_root) + 1 :]
    else:
        raise PermissionError("Access denied: path traversal detected")
    resolved = (host_root / relative).resolve() if relative else host_root
    try:
        resolved.relative_to(host_root)
    except ValueError:
        raise PermissionError("Access denied: path traversal detected") from None
    return str(resolved)


def _extract_thread_id_from_thread_data(thread_data: "ThreadDataState | None") -> str | None:
    """Extract thread_id from thread_data by inspecting workspace_path.

    The workspace path ends with
    ``threads/{thread_directory_name}/user-data/workspace``.
    """
    if thread_data is None:
        return None
    workspace_path = thread_data.get("workspace_path")
    if not workspace_path:
        return None
    normalized = workspace_path.replace("\\", "/").rstrip("/")
    parts = normalized.rsplit("/", 3)
    if len(parts) != 4 or not parts[-3]:
        return None
    name = parts[-3]
    try:
        return thread_id_from_directory(name) if name.startswith("~") else name
    except ValueError:
        return None


def _get_acp_workspace_host_path(thread_id: str | None = None) -> str | None:
    """Get the ACP workspace host filesystem path.

    When *thread_id* is provided, returns the per-thread workspace
    ``{base_dir}/threads/{thread_id}/acp-workspace/`` (not cached — the
    directory is created on demand by ``invoke_acp_agent_tool``).

    Falls back to the global ``{base_dir}/acp-workspace/`` when *thread_id*
    is ``None``; that result is cached after the first successful resolution.
    Returns ``None`` if the directory does not exist.
    """
    if thread_id is not None:
        try:
            from deerflow.config.paths import get_paths
            from deerflow.runtime.user_context import get_effective_user_id

            host_path = get_paths().acp_workspace_dir(thread_id, user_id=get_effective_user_id())
            if host_path.exists():
                return str(host_path)
        except Exception:
            pass
        return None

    cached = getattr(_get_acp_workspace_host_path, "_cached", None)
    if cached is not None:
        return cached
    try:
        from deerflow.config.paths import get_paths

        host_path = get_paths().base_dir / "acp-workspace"
        if host_path.exists():
            value = str(host_path)
            _get_acp_workspace_host_path._cached = value  # type: ignore[attr-defined]
            return value
    except Exception:
        pass
    return None


def _resolve_acp_workspace_path(path: str, thread_id: str | None = None) -> str:
    """Resolve a virtual ACP workspace path to a host filesystem path.

    Args:
        path: Virtual path (e.g. /mnt/acp-workspace/hello_world.py)
        thread_id: Current thread ID for per-thread workspace resolution.
                   When ``None``, falls back to the global workspace.

    Returns:
        Resolved host path.

    Raises:
        FileNotFoundError: If ACP workspace directory does not exist.
        PermissionError: If path traversal is detected.
    """
    _reject_path_traversal(path)

    host_path = _get_acp_workspace_host_path(thread_id)
    if host_path is None:
        raise FileNotFoundError(f"ACP workspace directory not available for path: {path}")

    if path == _ACP_WORKSPACE_VIRTUAL_PATH:
        return host_path

    relative = path[len(_ACP_WORKSPACE_VIRTUAL_PATH) :].lstrip("/")
    resolved = _join_path_preserving_style(host_path, relative)

    if "/" in host_path and "\\" not in host_path:
        base_path = posixpath.normpath(host_path)
        candidate_path = posixpath.normpath(resolved)
        try:
            if posixpath.commonpath([base_path, candidate_path]) != base_path:
                raise PermissionError("Access denied: path traversal detected")
        except ValueError:
            raise PermissionError("Access denied: path traversal detected") from None
        return resolved

    resolved_path = Path(resolved).resolve()
    try:
        resolved_path.relative_to(Path(host_path).resolve())
    except ValueError:
        raise PermissionError("Access denied: path traversal detected")

    return str(resolved_path)


def _get_mcp_allowed_paths() -> list[str]:
    """Get the list of allowed paths from MCP config for file system server."""
    allowed_paths = []
    try:
        from deerflow.config.extensions_config import get_extensions_config

        extensions_config = get_extensions_config()

        for _, server in extensions_config.mcp_servers.items():
            if not server.enabled:
                continue

            # Only check the filesystem server
            args = server.args or []
            # Check if args has server-filesystem package
            has_filesystem = any("server-filesystem" in arg for arg in args)
            if not has_filesystem:
                continue
            # Unpack the allowed file system paths in config
            for arg in args:
                if not arg.startswith("-") and arg.startswith("/"):
                    allowed_paths.append(arg.rstrip("/") + "/")

    except Exception:
        pass

    return allowed_paths


def _get_tool_config_int(name: str, key: str, default: int) -> int:
    try:
        tool_config = get_app_config().get_tool_config(name)
        if tool_config is not None and key in tool_config.model_extra:
            value = tool_config.model_extra.get(key)
            if isinstance(value, int):
                return value
    except Exception:
        pass
    return default


def _clamp_max_results(value: int, *, default: int, upper_bound: int) -> int:
    if value <= 0:
        return default
    return min(value, upper_bound)


def _resolve_max_results(name: str, requested: int, *, default: int, upper_bound: int) -> int:
    requested_max_results = _clamp_max_results(requested, default=default, upper_bound=upper_bound)
    configured_max_results = _clamp_max_results(
        _get_tool_config_int(name, "max_results", default),
        default=default,
        upper_bound=upper_bound,
    )
    return min(requested_max_results, configured_max_results)


def _resolve_local_read_path(path: str, thread_data: ThreadDataState | None) -> str:
    validate_local_tool_path(path, thread_data, read_only=True)
    if _is_skills_path(path) or _is_acp_workspace_path(path) or _is_custom_mount_path(path):
        # Mounted paths are resolved by the sandbox's PathMapping (which uses
        # acquire-time identity and provider state), not by tool-layer host
        # path reconstruction.
        return path
    return _resolve_and_validate_user_data_path(path, thread_data)


def _format_glob_results(root_path: str, matches: list[str], truncated: bool) -> str:
    if not matches:
        # A remote search can hit its output cap before any path survives the
        # Python-side filters; that is not evidence that nothing matches.
        if truncated:
            return f"Search under {root_path} stopped at its result limit with no files matched in the part it covered; results are incomplete. Narrow the path or pattern."
        return f"No files matched under {root_path}"

    lines = [f"Found {len(matches)} paths under {root_path}"]
    if truncated:
        lines[0] += f" (showing first {len(matches)})"
    lines.extend(f"{index}. {path}" for index, path in enumerate(matches, start=1))
    if truncated:
        lines.append("Results truncated. Narrow the path or pattern to see fewer matches.")
    return "\n".join(lines)


def _format_grep_results(root_path: str, matches: list[GrepMatch], truncated: bool) -> str:
    if not matches:
        if truncated:
            return f"Search under {root_path} stopped at its result limit with no matches in the part it covered; results are incomplete. Narrow the path or add a glob filter."
        return f"No matches found under {root_path}"

    lines = [f"Found {len(matches)} matches under {root_path}"]
    if truncated:
        lines[0] += f" (showing first {len(matches)})"
    lines.extend(f"{match.path}:{match.line_number}: {match.line}" for match in matches)
    if truncated:
        lines.append("Results truncated. Narrow the path or add a glob filter.")
    return "\n".join(lines)


def _grep_long_line_result(runtime: Runtime, text: str, coverage: GrepCoverage, query: dict, *, literal: bool, has_matches: bool, truncated: bool) -> str | ToolMessage:
    if truncated:
        return text if literal else f"{text}\nSkipped {coverage.long_lines} long line(s) before the result limit."

    # Keep retry identity with the originating result, never on the shared sandbox.
    if not literal:
        if any(char in query["pattern"] for char in r"\.^$*+?{}[]|()"):
            return f"{text}\nSkipped {coverage.long_lines} long line(s). Check relevant fixed terms with literal=true. Cite exact lines and timestamps only."
        text += f"\nIncomplete: {coverage.long_lines} long line(s) skipped. Repeat this search once with literal=true. Keep all other arguments unchanged."
        call_id = getattr(runtime, "tool_call_id", None)
        if not call_id:
            return text
        return ToolMessage(content=text, name="grep", tool_call_id=call_id, artifact={"grep_retry": query})

    for message in reversed(runtime.state.get("messages", [])):
        if is_real_user_message(message):
            break
        if isinstance(message, ToolMessage) and message.name == "grep" and isinstance(message.artifact, dict) and message.artifact.get("grep_retry") == query:
            if coverage.skipped_files:
                return f"{text}\nSome files were skipped. Results may be incomplete."
            if has_matches:
                return (
                    f"{text}\nLiteral search finished. Long lines included. No result limit reached. "
                    "If these hits answer the question, respond now without further checks. "
                    "Copy line numbers, timestamps and IDs exactly, including punctuation."
                )
            return f"{text}\nChecked {coverage.files} file(s), {coverage.lines} lines including {coverage.long_lines} long. 0 matches. Answer now for this keyword. No extra searches, reads or inferred details."
    return text


def _path_variants(path: str) -> set[str]:
    return {path, path.replace("\\", "/"), path.replace("/", "\\")}


def _path_separator_for_style(path: str) -> str:
    return "\\" if "\\" in path and "/" not in path else "/"


def _join_path_preserving_style(base: str, relative: str) -> str:
    if not relative:
        return base
    separator = _path_separator_for_style(base)
    normalized_relative = relative.replace("\\" if separator == "/" else "/", separator).lstrip("/\\")
    stripped_base = base.rstrip("/\\")
    return f"{stripped_base}{separator}{normalized_relative}"


def _path_parent(path: str) -> str:
    """Return a lexical parent without interning high-cardinality path parts."""
    if "\\" in path and "/" not in path:
        return ntpath.dirname(path)
    return posixpath.dirname(path)


def _sanitize_error(error: Exception, runtime: Runtime | None = None) -> str:
    """Sanitize an error message to avoid leaking host filesystem paths.

    In local-sandbox mode, resolved host paths in the error string are masked
    back to their virtual equivalents so that user-visible output never exposes
    the host directory layout.
    """
    msg = f"{type(error).__name__}: {error}"
    if runtime is not None and is_local_sandbox(runtime):
        thread_data = get_thread_data(runtime)
        # OSError renders filenames with repr(), escaping Windows backslashes.
        if isinstance(error, OSError):
            for filename in (error.filename, error.filename2):
                if filename is not None:
                    masked = mask_local_paths_in_output(os.fsdecode(filename), thread_data)
                    msg = msg.replace(repr(filename), repr(masked))
        msg = mask_local_paths_in_output(msg, thread_data)
    return msg


def _truncate_write_file_error_detail(detail: str, max_chars: int) -> str:
    """Middle-truncate write_file error details, preserving the head and tail."""
    if max_chars == 0:
        return detail
    if len(detail) <= max_chars:
        return detail
    total = len(detail)
    marker_max_len = len(f"\n... [write_file error truncated: {total} chars skipped] ...\n")
    kept = max(0, max_chars - marker_max_len)
    if kept == 0:
        return detail[:max_chars]
    head_len = kept // 2
    tail_len = kept - head_len
    skipped = total - kept
    marker = f"\n... [write_file error truncated: {skipped} chars skipped] ...\n"
    return f"{detail[:head_len]}{marker}{detail[-tail_len:] if tail_len > 0 else ''}"


def _format_write_file_error(
    requested_path: str,
    error: Exception,
    runtime: Runtime | None = None,
    *,
    max_chars: int = _DEFAULT_WRITE_FILE_ERROR_MAX_CHARS,
) -> str:
    """Return a bounded, sanitized error string for write_file failures."""
    header = f"Error: Failed to write file '{requested_path}'"
    detail = _sanitize_error(error, runtime)
    if max_chars == 0:
        return f"{header}: {detail}"
    detail_budget = max_chars - len(header) - 2
    if detail_budget <= 0:
        return _truncate_write_file_error_detail(f"{header}: {detail}", max_chars)
    return f"{header}: {_truncate_write_file_error_detail(detail, detail_budget)}"


def replace_virtual_path(path: str, thread_data: ThreadDataState | None) -> str:
    """Replace virtual /mnt/user-data paths with actual thread data paths.

    Mapping:
        /mnt/user-data/workspace/* -> thread_data['workspace_path']/*
        /mnt/user-data/uploads/* -> thread_data['uploads_path']/*
        /mnt/user-data/outputs/* -> thread_data['outputs_path']/*

    Args:
        path: The path that may contain virtual path prefix.
        thread_data: The thread data containing actual paths.

    Returns:
        The path with virtual prefix replaced by actual path.
    """
    if thread_data is None:
        return path

    mappings = _thread_virtual_to_actual_mappings(thread_data)
    if not mappings:
        return path

    # Longest-prefix-first replacement with segment-boundary checks.
    for virtual_base, actual_base in sorted(mappings.items(), key=lambda item: len(item[0]), reverse=True):
        if path == virtual_base:
            return actual_base
        if path.startswith(f"{virtual_base}/"):
            rest = path[len(virtual_base) :].lstrip("/")
            result = _join_path_preserving_style(actual_base, rest)
            if path.endswith("/") and not result.endswith(("/", "\\")):
                result += _path_separator_for_style(actual_base)
            return result

    return path


def _thread_virtual_to_actual_mappings(thread_data: ThreadDataState) -> dict[str, str]:
    """Build virtual-to-actual path mappings for a thread."""
    mappings: dict[str, str] = {}

    workspace = thread_data.get("workspace_path")
    uploads = thread_data.get("uploads_path")
    outputs = thread_data.get("outputs_path")

    if workspace:
        mappings[f"{VIRTUAL_PATH_PREFIX}/workspace"] = workspace
    if uploads:
        mappings[f"{VIRTUAL_PATH_PREFIX}/uploads"] = uploads
    if outputs:
        mappings[f"{VIRTUAL_PATH_PREFIX}/outputs"] = outputs

    # Also map the virtual root when all known dirs share the same parent.
    actual_dirs = [p for p in (workspace, uploads, outputs) if p]
    if actual_dirs:
        common_parent = _path_parent(actual_dirs[0])
        if all(_path_parent(path) == common_parent for path in actual_dirs):
            mappings[VIRTUAL_PATH_PREFIX] = common_parent

    return mappings


def _thread_actual_to_virtual_mappings(thread_data: ThreadDataState) -> dict[str, str]:
    """Build actual-to-virtual mappings for output masking."""
    return {actual: virtual for virtual, actual in _thread_virtual_to_actual_mappings(thread_data).items()}


@lru_cache(maxsize=256)
def _mask_source_roots(host_base: str) -> tuple[str, ...]:
    """Return lexical and filesystem-resolved spellings without ``pathlib``.

    ``PurePath`` interns every path component. That is useful for long-lived
    paths but wasteful for one-off thread IDs, because evicting DeerFlow's LRU
    does not shrink the interpreter's intern/allocator high-water mark. The
    bounded cache avoids repeating ``realpath`` walks for every glob/grep match
    without retaining an unbounded set of thread roots.
    """
    raw = os.path.normpath(host_base)
    resolved = os.path.realpath(host_base)
    return (raw,) if resolved == raw else (raw, resolved)


@lru_cache(maxsize=16)
def _compiled_mask_patterns(sources: tuple[tuple[str, str], ...]) -> tuple[tuple[re.Pattern[str], str, str], ...]:
    """Compile patterns for the small, process-stable source set.

    Per-user and per-thread sources must never be passed here; they are handled
    by the non-retaining scanner in ``replace_output_path_matches``.
    """
    # The segment boundary and path tail are owned by
    # ``deerflow.sandbox.path_patterns`` so the static regex path and dynamic
    # scanner cannot drift.
    #
    # ``separator_agnostic=True`` is required here: output separators are
    # outside this layer's control. ``LocalSandbox`` needs it for the same
    # reason — its forward resolution spells Windows paths with forward
    # slashes even though its bases are resolved natively.
    compiled: list[tuple[re.Pattern[str], str, str]] = []
    for host_base, virtual_base in sources:
        seen: set[str] = set()
        for root in _mask_source_roots(host_base):
            for variant in sorted(_path_variants(root)):
                if variant in seen:
                    continue
                seen.add(variant)
                compiled.append((build_output_mask_pattern(variant, separator_agnostic=True), variant, virtual_base))
    return tuple(compiled)


def mask_local_paths_in_output(output: str, thread_data: ThreadDataState | None) -> str:
    """Mask host absolute paths from local sandbox output using virtual paths.

    Handles user-data paths (per-thread), skills paths (global + per-user
    custom + managed integrations), and ACP workspace paths (per-thread).
    """
    # Build the ordered (host_base, virtual_base) source list. Order is
    # preserved from the original implementation: skills, then per-user
    # custom/integration skills, then ACP workspace, then user-data mappings (longest
    # host path first). Custom mount host paths are masked by
    # LocalSandbox._reverse_resolve_paths_in_output().
    stable_sources: list[tuple[str, str]] = []
    dynamic_sources: list[tuple[str, str]] = []

    skills_host = _get_skills_host_path()
    if skills_host:
        stable_sources.append((skills_host, _get_skills_container_path()))

    # Per-user custom skills: mask host paths under the user's custom
    # skills directory back to /mnt/skills/custom. The sandbox's
    # _reverse_resolve_path handles this for its own operations, but
    # mask_local_paths_in_output serves as a safety net for edge cases
    # where host paths appear in output that bypassed sandbox resolution.
    try:
        from deerflow.config.paths import get_paths
        from deerflow.runtime.user_context import get_effective_user_id

        user_id = get_effective_user_id()
        user_custom_dir = get_paths().user_custom_skills_dir(user_id)
        integrations_dir = get_paths().integration_skills_dir()
        if user_custom_dir.exists():
            skills_container = _get_skills_container_path()
            dynamic_sources.append((str(user_custom_dir), f"{skills_container}/custom"))
        if integrations_dir.exists():
            skills_container = _get_skills_container_path()
            stable_sources.append((str(integrations_dir), f"{skills_container}/integrations"))
    except Exception:
        pass

    acp_host = _get_acp_workspace_host_path(_extract_thread_id_from_thread_data(thread_data))
    if acp_host:
        dynamic_sources.append((acp_host, _ACP_WORKSPACE_VIRTUAL_PATH))

    if thread_data is not None:
        mappings = _thread_actual_to_virtual_mappings(thread_data)
        for actual_base, virtual_base in sorted(mappings.items(), key=lambda item: len(item[0]), reverse=True):
            dynamic_sources.append((actual_base, virtual_base))

    if not stable_sources and not dynamic_sources:
        return output

    result = output
    static_patterns = _compiled_mask_patterns(tuple(stable_sources)) if stable_sources else ()
    for pattern, base, virtual in static_patterns:

        def replace_match(match: re.Match, _base: str = base, _virtual: str = virtual) -> str:
            matched_path = match.group(0)
            if matched_path == _base:
                return _virtual
            relative = normalize_mask_tail(matched_path[len(_base) :])
            return f"{_virtual}/{relative}" if relative else _virtual

        result = pattern.sub(replace_match, result)

    for host_base, virtual_base in dynamic_sources:
        for root in _mask_source_roots(host_base):
            result = replace_output_path_matches(
                result,
                root,
                virtual_base,
                separator_agnostic=True,
            )

    return result


def mask_custom_mount_paths_in_output(output: str) -> str:
    """Mask configured custom-mount host paths back to their virtual container paths."""
    custom_mounts = _get_custom_mounts()
    if not custom_mounts:
        return output
    result = output
    for mount in sorted(custom_mounts, key=lambda item: len(str(item.host_path)), reverse=True):
        container_path = mount.container_path.rstrip("/")
        if not container_path or _is_reserved_custom_mount_container_path(container_path):
            continue
        for root in _mask_source_roots(str(mount.host_path)):
            result = replace_output_path_matches(
                result,
                root,
                container_path,
                separator_agnostic=True,
            )
    return result


def _windows_incompatible_path_reason(path: str) -> str | None:
    """Return why *path* is not portable, or None when every segment is fine."""
    normalised = path.replace("\\", "/")
    for segment in normalised.split("/"):
        reason = windows_incompatible_segment(segment)
        if reason:
            return reason
    return None


def _host_path_exists(candidate: str) -> bool:
    """Return True when *candidate* is already on the host filesystem.

    ``pathlib`` and the Win32 ANSI APIs strip a trailing space or dot, so a
    file created with those characters is checked again with the Windows
    extended-length path prefix. Virtual ``/mnt/...`` paths are not rewritten.
    """
    try:
        if os.path.lexists(candidate):
            return True
    except OSError:
        pass
    if os.name != "nt":
        return False
    normalized = candidate.replace("/", "\\")
    if len(normalized) < 3 or normalized[1] != ":" or normalized[2] != "\\":
        return False
    if normalized.startswith("\\\\?\\"):
        return False
    try:
        return os.path.lexists("\\\\?\\" + normalized)
    except OSError:
        return False


def _stored_host_path_exists(path: str, thread_data: ThreadDataState | None) -> bool:
    """Return True when *path* already names a host file or directory.

    ``/mnt/user-data`` paths are resolved through *thread_data*. The literal
    path is also checked so a name that exists inside the sandbox mount is
    recognized. A missing mapping does not count as stored.
    """
    candidates: list[str] = []
    if path == VIRTUAL_PATH_PREFIX or path.startswith(f"{VIRTUAL_PATH_PREFIX}/"):
        if thread_data is not None:
            try:
                resolved = replace_virtual_path(path, thread_data)
            except Exception:
                resolved = None
            if resolved and resolved != path:
                candidates.append(resolved)
        candidates.append(path)
    else:
        candidates.append(path)
    return any(_host_path_exists(candidate) for candidate in candidates)


def _reject_unstored_windows_incompatible_path(path: str, thread_data: ThreadDataState | None) -> None:
    """Reject a non-portable path unless that exact path is already stored."""
    reason = _windows_incompatible_path_reason(path)
    if reason is None:
        return
    if _stored_host_path_exists(path, thread_data):
        return
    raise PermissionError(f"Access denied: {reason}")


def _reject_path_traversal(path: str) -> None:
    """Reject paths that contain '..' segments to prevent directory traversal.

    Windows reserved names and trailing dots or spaces are intentionally not
    checked here. Portability is enforced when a path is created, not on every
    read of a name the host already stored.
    """
    # Normalise to forward slashes, then check for '..' segments.
    normalised = path.replace("\\", "/")
    for segment in normalised.split("/"):
        if segment == "..":
            raise PermissionError("Access denied: path traversal detected")


def _normalize_virtual_posix_path(path: str) -> str:
    """Normalize a virtual POSIX path and collapse leading double slashes."""
    normalized = posixpath.normpath(path.replace("\\", "/"))
    if normalized.startswith("//"):
        normalized = "/" + normalized.lstrip("/")
    return normalized


def _reject_readonly_virtual_write_path(path: str) -> None:
    """Block writes to read-only virtual roots across all sandbox providers."""
    normalized = _normalize_virtual_posix_path(path)
    if _is_skills_path(normalized):
        raise PermissionError(f"Write access to skills path is not allowed: {path}")
    if _is_acp_workspace_path(normalized):
        raise PermissionError(f"Write access to ACP workspace is not allowed: {path}")


def validate_local_tool_path(path: str, thread_data: ThreadDataState | None, *, read_only: bool = False) -> None:
    """Validate that a virtual path is allowed for local-sandbox access.

    This function is a security gate — it checks whether *path* may be
    accessed and raises on violation.  It does **not** resolve the virtual
    path to a host path. Sandbox-backed readers should keep mounted paths
    virtual and let the provider's mount table resolve them.

    Allowed virtual-path families:
      - ``/mnt/user-data/*``  — always allowed (read + write)
      - ``/mnt/user-data``    — the bare root, allowed only when *read_only* is True
      - ``/mnt/skills/*``     — allowed only when *read_only* is True
      - ``/mnt/acp-workspace/*`` — allowed only when *read_only* is True
      - Custom mount paths (from config.yaml) — respects per-mount ``read_only`` flag

    Args:
        path: The virtual path to validate.
        thread_data: Thread data (must be present for local sandbox).
        read_only: When True, skills and ACP workspace paths are permitted.

    Raises:
        SandboxRuntimeError: If thread data is missing.
        PermissionError: If the path is not allowed or contains traversal.
    """
    if thread_data is None:
        raise SandboxRuntimeError("Thread data not available for local sandbox")

    _reject_path_traversal(path)
    # Creating a non-portable name is rejected. Reading, and editing a file
    # that is already stored under that name, is not.
    if not read_only:
        _reject_unstored_windows_incompatible_path(path, thread_data)

    # Skills paths — read-only access only
    if _is_skills_path(path):
        if not read_only:
            raise PermissionError(f"Write access to skills path is not allowed: {path}")
        return

    # ACP workspace paths — read-only access only
    if _is_acp_workspace_path(path):
        if not read_only:
            raise PermissionError(f"Write access to ACP workspace is not allowed: {path}")
        return

    # User-data paths. The bare root passes for reads because the local
    # provider maps it for parity with AIO; the resolver still rejects it,
    # and only ls lists it, one allowed directory at a time.
    if path.startswith(f"{VIRTUAL_PATH_PREFIX}/") or (read_only and path == VIRTUAL_PATH_PREFIX):
        return

    # Custom mount paths — respect read_only config
    if _is_custom_mount_path(path):
        mount = _get_custom_mount_for_path(path)
        if mount and mount.read_only and not read_only:
            raise PermissionError(f"Write access to read-only mount is not allowed: {path}")
        return

    raise PermissionError(f"Only paths under {VIRTUAL_PATH_PREFIX}/, {_get_skills_container_path()}/, {_ACP_WORKSPACE_VIRTUAL_PATH}/, or configured mount paths are allowed")


def _validate_resolved_user_data_path(resolved: Path, thread_data: ThreadDataState) -> None:
    """Verify that a resolved host path stays inside allowed per-thread roots.

    Raises PermissionError if the path escapes workspace/uploads/outputs.
    """
    allowed_roots = [
        Path(p).resolve()
        for p in (
            thread_data.get("workspace_path"),
            thread_data.get("uploads_path"),
            thread_data.get("outputs_path"),
        )
        if p is not None
    ]

    if not allowed_roots:
        raise SandboxRuntimeError("No allowed local sandbox directories configured")

    for root in allowed_roots:
        try:
            resolved.relative_to(root)
            return
        except ValueError:
            continue

    raise PermissionError("Access denied: path traversal detected")


def _resolve_and_validate_user_data_path(path: str, thread_data: ThreadDataState) -> str:
    """Resolve a /mnt/user-data virtual path and validate it stays in bounds.

    Returns the resolved host path string.
    """
    resolved_str = replace_virtual_path(path, thread_data)
    resolved = Path(resolved_str).resolve()
    _validate_resolved_user_data_path(resolved, thread_data)
    return str(resolved)


def _user_data_root_dirs(path: str, thread_data: ThreadDataState) -> dict[str, str] | None:
    """Map virtual to host workspace/uploads/outputs when *path* is the user-data root.

    The local provider maps the root so ``ls`` matches AIO, but its host
    directory can hold more than the three allowed directories. Callers list
    each of them instead of walking the root. Any other path returns None.
    """
    mappings = _thread_virtual_to_actual_mappings(thread_data)
    user_data_root = mappings.pop(VIRTUAL_PATH_PREFIX, None)
    if user_data_root is None or Path(replace_virtual_path(path, thread_data)).resolve() != Path(user_data_root).resolve():
        return None
    return mappings


def _list_user_data_root(sandbox: Sandbox, user_data_dirs: dict[str, str]) -> list[str]:
    """List each allowed directory and one level below it, matching ls depth 2."""
    entries: list[str] = []
    for virtual_dir, actual_dir in user_data_dirs.items():
        entries.append(f"{virtual_dir}/")
        entries.extend(sandbox.list_dir(actual_dir, max_depth=1))
    return entries


def _is_non_file_url_token(token: str) -> bool:
    """Return True for URL tokens that should not be interpreted as paths."""
    values = [token]
    if "=" in token:
        values.append(token.split("=", 1)[1])

    for value in values:
        match = _URL_WITH_SCHEME_PATTERN.match(value)
        if match and not value.lower().startswith("file://"):
            return True
    return False


def _non_file_url_spans(command: str) -> list[tuple[int, int]]:
    spans = []
    for match in _URL_IN_COMMAND_PATTERN.finditer(command):
        if not match.group().lower().startswith("file://"):
            spans.append(match.span())
    return spans


def _is_in_spans(position: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= position < end for start, end in spans)


def _has_dotdot_path_segment(token: str) -> bool:
    if _is_non_file_url_token(token):
        return False
    return bool(_DOTDOT_PATH_SEGMENT_PATTERN.search(token))


def _split_shell_tokens(command: str) -> list[str]:
    try:
        normalized = command.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ; ")
        lexer = shlex.shlex(normalized, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        return list(lexer)
    except ValueError:
        # The shell will reject malformed quoting later; keep validation
        # best-effort instead of turning syntax errors into security messages.
        return command.split()


_SHELL_PATH_HARD_TERMINATORS = frozenset("\"'`;&|<>()")

_AWK_COMMAND_NAMES = frozenset({"awk", "gawk", "mawk", "nawk"})
# awk options whose value is the next word. ``-f`` is handled separately: it
# means there is no inline program, so the first operand is an input file. Any
# other option (gawk's ``--assign``, ``-e``, ...) may also consume the next
# word, so it forfeits the exemption.
_AWK_OPTIONS_WITH_VALUE = frozenset({"-F", "-v"})
# Command words that can make a later ``awk`` word run something other than
# awk, or re-read quoted text: definitions (``alias``, ``function``, ``name()``
# handled in the walk), ``eval``, sourcing, ``hash -p``, ``enable -f`` (loads a
# builtin under any name) and a ``PATH`` rebind.
# Any of them anywhere in the command forfeits the exemption for the whole
# command; the words are compared after basename reduction.
_AWK_EXEMPTION_BLOCKING_COMMANDS = frozenset({".", "alias", "autoload", "enable", "eval", "function", "hash", "source"})
# ``name[...]=`` at a command start is never an environment prefix for awk, but
# zsh's ``functions[awk]=...`` / ``aliases[awk]=...`` define a function or alias.
_SHELL_ARRAY_ASSIGNMENT_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\[")
# awk keywords after which ``/`` opens a regex literal (``print /re/``), and the
# keywords whose closing ``)`` is followed by a pattern (``if (x) /re/``) rather
# than a divisor (``($2+$3)/2``).
_AWK_REGEX_KEYWORDS = frozenset({"case", "delete", "do", "else", "exit", "getline", "in", "print", "printf", "return"})
_AWK_CONDITION_KEYWORDS = frozenset({"for", "if", "while"})
_AWK_WORD_CHARS = frozenset(string.ascii_letters + string.digits + "_")
_SHELL_WORD_OPERATOR_CHARS = frozenset(";&|()<>\n\r")
_SHELL_ARITHMETIC_CHARS = frozenset(string.ascii_letters + string.digits + "_ \t\r\n+-*/%<>=!&|^~?:,[]")
_SHELL_ARITHMETIC_VARIABLE_PATTERN = re.compile(r"\$(?:\{#?[A-Za-z_][A-Za-z0-9_]*\}|\{[0-9]+\}|[A-Za-z_][A-Za-z0-9_]*|[0-9]+)")


def _awk_word_before(program: str, position: int) -> str | None:
    """The identifier, number or ``]`` that ends just before *position*, or None.

    Scans backward over spaces and tabs only, so the token must sit on the same
    line. Returns ``"]"`` or ``")"`` for a closing bracket, the word for an
    identifier or number, and None for anything else (operators, punctuation,
    start of line).
    """
    end = position
    while end > 0 and program[end - 1] in " \t":
        end -= 1
    if end == 0:
        return None
    if program[end - 1] in "])":
        return program[end - 1]
    start = end
    while start > 0 and program[start - 1] in _AWK_WORD_CHARS:
        start -= 1
    return program[start:end] or None


def _awk_program_code_spans(program: str, offset: int) -> list[tuple[int, int]] | None:
    """Spans of *program* (shifted by *offset*) that awk reads as code, not string text.

    A ``$NAME/`` in awk code is a field reference; inside a string literal it
    is text that ``system("...")`` or ``getline < "..."`` may hand to a shell,
    so string literals are left out. Rather than lex awk fully, walk the
    program once: a ``"`` toggles a string literal (``\\`` escapes inside),
    ``#`` outside one starts a comment that runs to the end of the line, and
    inside a literal ``/`` and ``#`` are plain text (``split($0, p, "/")``).
    A ``/`` outside a literal must be division, which in awk follows an
    identifier, number, ``]`` or a ``)`` that does not close an ``if``,
    ``while`` or ``for`` condition, all on the same line. Any other ``/``
    (``gsub(/"/, ...)``, ``if (x) /re/``, a ``/`` at the start of a line)
    opens a regex literal whose ``"`` would desynchronise the tracker, so
    return None and the caller grants no exemption.
    """
    spans: list[tuple[int, int]] = []
    in_string = False
    segment_start = 0
    open_parens: list[int] = []
    last_closed_opener: int | None = None
    position = 0
    while position < len(program):
        char = program[position]
        if in_string:
            if char == "\\":
                position += 1
            elif char == '"':
                in_string = False
                segment_start = position + 1
        elif char == '"':
            spans.append((offset + segment_start, offset + position))
            in_string = True
        elif char == "#":
            newline = program.find("\n", position)
            position = len(program) if newline == -1 else newline
            continue
        elif char == "(":
            open_parens.append(position)
        elif char == ")":
            last_closed_opener = open_parens.pop() if open_parens else None
        elif char == "/":
            word = _awk_word_before(program, position)
            if word == ")":
                if last_closed_opener is None or _awk_word_before(program, last_closed_opener) in _AWK_CONDITION_KEYWORDS:
                    return None
            elif word is None or word in _AWK_REGEX_KEYWORDS:
                return None
        position += 1
    if not in_string:
        spans.append((offset + segment_start, offset + len(program)))
    return spans


class _ShellWord:
    """One word of a scanned shell command.

    ``text`` is the word with quotes removed; ``single_quoted`` is the span of
    the word's content in the original command when the whole word is exactly
    one single-quoted string, else None. ``kind`` is ``"word"``, ``"op"`` (a
    command separator, including ``(`` and ``)``) or ``"redir"``.
    """

    __slots__ = ("kind", "single_quoted", "text")

    def __init__(self, kind: str, text: str, single_quoted: tuple[int, int] | None = None) -> None:
        self.kind = kind
        self.text = text
        self.single_quoted = single_quoted


def _shell_arithmetic_end(command: str, start: int) -> int | None:
    """End of a simple ``$((...))``, without strings or command substitutions.

    Only ordinary arithmetic and simple variable/length expansions qualify.
    Unknown parameter operators, quoting and executable substitutions forfeit
    the exemption instead of guessing where the expression ends.
    """
    position = start + 3
    depth = 0
    while position < len(command):
        char = command[position]
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                return position + 2 if command.startswith("))", position) else None
            depth -= 1
        elif char == "$":
            variable = _SHELL_ARITHMETIC_VARIABLE_PATTERN.match(command, position)
            if variable is None:
                return None
            position = variable.end()
            continue
        elif char not in _SHELL_ARITHMETIC_CHARS:
            return None
        position += 1
    return None


def _scan_shell_words(command: str, arithmetic_spans: list[tuple[int, int]] | None = None) -> list[list[_ShellWord]] | None:
    """Split *command* into word lists, one per command context, bash-style.

    The first list is the top-level command; every ``$(...)`` substitution adds
    its own list, since quoting starts afresh inside it and its first word is
    a command. Single quotes, double quotes with ``\\`` escapes, ``\\x``
    escapes, ``#`` comments at the start of a word, ``2>``-style redirections
    and the ``;``, ``&&``, ``||``, ``|``, ``|&``, ``&``, ``(``, ``)`` and
    newline separators follow bash. Returns None, so that no exemption is
    granted, for anything it does not model: a backslash-newline (bash splices
    the lines before parsing, which can spell ``awk`` across lines), backticks,
    ``$'...'`` strings, a heredoc, an unmatched ``)`` and unbalanced quotes.
    Simple arithmetic expansions are opaque words; optionally collect their
    content spans separately from command substitutions and shell comments.
    """
    if "\\\n" in command or "\\\r" in command:
        return None
    contexts: list[list[_ShellWord]] = []

    def scan(position: int, nested: bool) -> int | None:
        items: list[_ShellWord] = []
        contexts.append(items)
        text: list[str] = []
        quoted_spans: list[tuple[int, int]] = []
        in_word = False
        plain_so_far = True  # no quotes or substitutions seen in this word yet
        depth = 0
        n = len(command)

        def flush() -> None:
            nonlocal text, quoted_spans, in_word, plain_so_far
            if in_word:
                joined = "".join(text)
                span = quoted_spans[0] if len(quoted_spans) == 1 and quoted_spans[0][1] - quoted_spans[0][0] == len(joined) else None
                items.append(_ShellWord("word", joined, span))
            text, quoted_spans, in_word, plain_so_far = [], [], False, True

        while position < n:
            char = command[position]
            if char in " \t":
                flush()
                position += 1
            elif char == "#" and not in_word:
                newline = command.find("\n", position)
                position = n if newline == -1 else newline
            elif char in _SHELL_WORD_OPERATOR_CHARS:
                if char in "<>" and in_word and plain_so_far and "".join(text).isdigit():
                    text, in_word = [], False  # ``2>``: the digits belong to the operator
                flush()
                if char == ")":
                    if depth == 0:
                        return position + 1 if nested else None
                    depth -= 1
                    items.append(_ShellWord("op", ")"))
                    position += 1
                    continue
                if char == "(":
                    depth += 1
                end = position + 1
                group = "&|" if char in "&|" else "<>&|" if char in "<>" else ""
                while end < n and command[end] in group:
                    end += 1
                operator = command[position:end]
                if operator.startswith("<<") and not operator.startswith("<<<"):
                    return None  # heredoc bodies are re-read by the shell
                items.append(_ShellWord("redir" if char in "<>" else "op", operator))
                position = end
            elif char == "`":
                return None
            elif char == "'":
                end = command.find("'", position + 1)
                if end == -1:
                    return None
                quoted_spans.append((position + 1, end))
                text.append(command[position + 1 : end])
                in_word, plain_so_far = True, False
                position = end + 1
            elif char == '"':
                position += 1
                while position < n and command[position] != '"':
                    if command[position] == "\\":
                        position += 2
                    elif command[position] == "`":
                        return None
                    elif command.startswith("$((", position):
                        after = _shell_arithmetic_end(command, position)
                        if after is None:
                            return None
                        if arithmetic_spans is not None:
                            arithmetic_spans.append((position + 3, after - 2))
                        position = after
                    elif command.startswith("$(", position):
                        after = scan(position + 2, True)
                        if after is None:
                            return None
                        position = after
                    else:
                        position += 1
                if position >= n:
                    return None
                text.append("\x00")  # opaque: content is never a bare awk program
                in_word, plain_so_far = True, False
                position += 1
            elif command.startswith("$'", position):
                return None
            elif command.startswith("$((", position):
                after = _shell_arithmetic_end(command, position)
                if after is None:
                    return None
                if arithmetic_spans is not None:
                    arithmetic_spans.append((position + 3, after - 2))
                text.append("\x00")
                in_word, plain_so_far = True, False
                position = after
            elif command.startswith("$(", position):
                after = scan(position + 2, True)
                if after is None:
                    return None
                text.append("\x00")
                in_word, plain_so_far = True, False
                position = after
            elif char == "\\":
                if position + 1 >= n:
                    return None
                text.append(command[position + 1])
                in_word, plain_so_far = True, False
                position += 2
            else:
                text.append(char)
                in_word = True
                position += 1
        flush()
        if nested or depth:
            return None
        return position

    if scan(0, False) is None:
        return None
    return contexts


def _awk_inline_program_span(items: list[_ShellWord], index: int) -> tuple[tuple[int, int] | None, int]:
    """Return the span of a wholly single-quoted awk program and the next index."""
    while index < len(items):
        item = items[index]
        if item.kind == "op":
            break
        if item.kind == "redir" or item.text in _AWK_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if item.text == "--file" or item.text.startswith(("-f", "--file=")):
            return None, index + 1
        if item.text == "--":
            index += 1
            break
        if not item.text.startswith("-") or item.text == "-":
            break
        if not item.text.startswith(("-F", "-v")):
            return None, index + 1
        index += 1
    if index < len(items) and items[index].kind == "word" and items[index].single_quoted is not None:
        return items[index].single_quoted, index + 1
    return None, index + 1


def _shell_commands_for_exemptions(command: str, arithmetic_spans: list[tuple[int, int]] | None = None) -> list[tuple[str, list[_ShellWord]]] | None:
    """Command names and arguments, unless shell syntax can redefine/re-read them."""
    contexts = _scan_shell_words(command, arithmetic_spans)
    if contexts is None:
        return None

    commands: list[tuple[str, list[_ShellWord]]] = []
    for items in contexts:
        at_command_start = True
        index = 0
        while index < len(items):
            item = items[index]
            if item.text.startswith("PATH=") or (index + 1 < len(items) and items[index + 1].kind == "op" and items[index + 1].text.startswith("(")):
                return None  # PATH rebind or ``name ()`` function definition
            if at_command_start and item.kind == "word" and _SHELL_ARRAY_ASSIGNMENT_PATTERN.match(item.text):
                return None  # zsh ``functions[awk]=...`` / ``aliases[awk]=...``
            if item.kind == "op":
                at_command_start = True
                index += 1
                continue
            if item.kind == "redir":
                index += 1 if item.text.endswith("&") and item.text not in ("&>", "&>>") else 2
                continue
            if not at_command_start:
                index += 1
                continue
            if _is_shell_assignment(item.text):
                index += 1
                continue
            name = item.text.rsplit("/", 1)[-1]
            if name in _LOCAL_BASH_COMMAND_PREFIX_KEYWORDS or name in _LOCAL_BASH_COMMAND_END_KEYWORDS or name in _LOCAL_BASH_COMMAND_WRAPPERS:
                index += 1
                continue
            if name in _AWK_EXEMPTION_BLOCKING_COMMANDS:
                return None
            at_command_start = False
            argument_end = index + 1
            while argument_end < len(items) and items[argument_end].kind != "op":
                argument_end += 1
            commands.append((name, items[index + 1 : argument_end]))
            index += 1
    return commands


def _awk_program_field_spans(command: str) -> list[tuple[int, int]]:
    """Spans where ``$NAME/`` is an awk field reference rather than a path.

    Only wholly single-quoted awk-family inline programs qualify. The shared
    shell scanner rejects definitions, re-reading commands and uncertain shell
    syntax. Awk string literals and ambiguous regex syntax remain checked.
    """
    field_spans: list[tuple[int, int]] = []
    for name, arguments in _shell_commands_for_exemptions(command) or []:
        if name in _AWK_COMMAND_NAMES:
            program, _ = _awk_inline_program_span(arguments, 0)
            if program is None:
                continue
            start, end = program
            field_spans.extend(_awk_program_code_spans(command[start:end], start) or [])
    return field_spans


def _absolute_path_token_occurrences(command: str, tokens: list[str]) -> list[tuple[int, int, str]]:
    """Locate contiguous occurrences of path-bearing shell tokens in *command*.

    shlex strips quotes, so a quoted path with spaces is one token. Occurrences
    stay tied to their position so a later quoted ``.../CON notes.txt`` cannot
    excuse an earlier real ``/.../CON``. Tokens that are not a contiguous
    substring (newline normalization, escapes) yield no occurrence.
    """
    occurrences: list[tuple[int, int, str]] = []
    for token in tokens:
        if "/" not in token:
            continue
        start = command.find(token)
        while start != -1:
            occurrences.append((start, start + len(token), token))
            start = command.find(token, start + 1)
    return occurrences


def _extend_absolute_path_within_span(command: str, match_start: int, span_end: int) -> str:
    """Continue a regex path through spaces inside one shell word.

    Stop before quotes and shell metacharacters the absolute-path regex already
    treats as boundaries, so a trailing dot is not hidden by a closing quote.
    """
    chars: list[str] = []
    for char in command[match_start:span_end]:
        if char in _SHELL_PATH_HARD_TERMINATORS:
            break
        chars.append(char)
    return "".join(chars)


def _shell_absolute_path_candidate(command: str, occurrences: list[tuple[int, int, str]], match: re.Match[str]) -> str | None:
    """Return the path to validate for one regex match, or None if already covered.

    A match that starts a shell word is validated as that whole word. A later
    match inside that same absolute-path word is skipped. A match embedded in a
    larger word is extended through spaces only up to a hard terminator.
    """
    covering = [item for item in occurrences if item[0] <= match.start() < item[1]]
    if not covering:
        return match.group()
    start, end, token = max(covering, key=lambda item: item[1] - item[0])
    if token.startswith("/") and start == match.start():
        return token
    if token.startswith("/") and start < match.start():
        return None
    extended = _extend_absolute_path_within_span(command, match.start(), end)
    return extended or match.group()


def _is_shell_command_separator(token: str) -> bool:
    return token in _SHELL_COMMAND_SEPARATORS


def _is_shell_redirection_operator(token: str) -> bool:
    return token in _SHELL_REDIRECTION_OPERATORS


def _is_shell_assignment(token: str) -> bool:
    name, separator, _ = token.partition("=")
    if not separator or not name:
        return False
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name))


def _reject_allowed_bash_path(path: str, thread_data: ThreadDataState | None) -> None:
    """Traversal always; portability only when the host path is not stored yet."""
    _reject_path_traversal(path)
    _reject_unstored_windows_incompatible_path(path, thread_data)


def _is_allowed_local_bash_absolute_path(
    path: str,
    allowed_paths: list[str],
    *,
    allow_system_paths: bool,
    thread_data: ThreadDataState | None,
) -> bool:
    # Check for MCP filesystem server allowed paths
    if any(path.startswith(allowed_path) or path == allowed_path.rstrip("/") for allowed_path in allowed_paths):
        _reject_allowed_bash_path(path, thread_data)
        return True

    if path == VIRTUAL_PATH_PREFIX or path.startswith(f"{VIRTUAL_PATH_PREFIX}/"):
        _reject_allowed_bash_path(path, thread_data)
        return True

    # Allow skills container path (resolved by tools.py before passing to sandbox)
    if _is_skills_path(path):
        _reject_allowed_bash_path(path, thread_data)
        return True

    # Allow ACP workspace path (path-traversal check only)
    if _is_acp_workspace_path(path):
        _reject_allowed_bash_path(path, thread_data)
        return True

    # Allow custom mount container paths
    if _is_custom_mount_path(path):
        _reject_allowed_bash_path(path, thread_data)
        return True

    if allow_system_paths and any(path == prefix.rstrip("/") or path.startswith(prefix) for prefix in _LOCAL_BASH_SYSTEM_PATH_PREFIXES):
        return True

    return False


def _next_cd_target(tokens: list[str], start_index: int) -> tuple[str | None, int]:
    index = start_index
    while index < len(tokens):
        token = tokens[index]
        if _is_shell_command_separator(token):
            return None, index
        if _is_shell_redirection_operator(token):
            index += 2
            continue
        if token == "--":
            index += 1
            continue
        if token in {"-L", "-P", "-e", "-@"}:
            index += 1
            continue
        if token.startswith("-") and token != "-":
            index += 1
            continue
        return token, index + 1
    return None, index


def _validate_local_bash_cwd_target(command_name: str, target: str | None, allowed_paths: list[str], thread_data: ThreadDataState | None) -> None:
    if target is None or target == "-":
        raise PermissionError(f"Unsafe working directory change in command: {command_name}. Use paths under {VIRTUAL_PATH_PREFIX}")
    if target.startswith(("$", "`")):
        raise PermissionError(f"Unsafe working directory change in command: {command_name} {target}. Use paths under {VIRTUAL_PATH_PREFIX}")
    if target.startswith("~"):
        raise PermissionError(f"Unsafe working directory change in command: {command_name} {target}. Use paths under {VIRTUAL_PATH_PREFIX}")
    if target.startswith("/"):
        _reject_path_traversal(target)
        if not _is_allowed_local_bash_absolute_path(target, allowed_paths, allow_system_paths=False, thread_data=thread_data):
            raise PermissionError(f"Unsafe working directory change in command: {command_name} {target}. Use paths under {VIRTUAL_PATH_PREFIX}")


def _validate_local_bash_root_path_args(command_name: str, tokens: list[str], start_index: int) -> None:
    if command_name not in _LOCAL_BASH_ROOT_PATH_COMMANDS:
        return

    index = start_index
    while index < len(tokens):
        token = tokens[index]
        if _is_shell_command_separator(token):
            return
        if _is_shell_redirection_operator(token):
            index += 2
            continue
        if token == "/" and not _is_non_file_url_token(token):
            raise PermissionError(f"Unsafe absolute paths in command: /. Use paths under {VIRTUAL_PATH_PREFIX}")
        index += 1


def _validate_local_bash_shell_tokens(command: str, allowed_paths: list[str], tokens: list[str], thread_data: ThreadDataState | None) -> None:
    """Conservatively reject relative path escapes missed by absolute-path scanning."""
    if re.search(r"\$\([^)]*\b(?:cd|pushd)\b", command):
        raise PermissionError(f"Unsafe working directory change in command substitution. Use paths under {VIRTUAL_PATH_PREFIX}")
    if _CDPATH_PATTERN.search(command):
        raise PermissionError(f"Unsafe working directory change via CDPATH. Use paths under {VIRTUAL_PATH_PREFIX}")

    for token in tokens:
        if _is_shell_command_separator(token) or _is_shell_redirection_operator(token):
            continue
        if _has_dotdot_path_segment(token):
            raise PermissionError("Access denied: path traversal detected")

    at_command_start = True
    index = 0
    while index < len(tokens):
        token = tokens[index]

        if _is_shell_command_separator(token):
            at_command_start = True
            index += 1
            continue

        if _is_shell_redirection_operator(token):
            index += 1
            continue

        if at_command_start and _is_shell_assignment(token):
            index += 1
            continue

        command_name = token.rsplit("/", 1)[-1]
        if at_command_start and command_name in _LOCAL_BASH_COMMAND_PREFIX_KEYWORDS | _LOCAL_BASH_COMMAND_END_KEYWORDS:
            index += 1
            continue

        if not at_command_start:
            index += 1
            continue

        at_command_start = False
        if command_name in _LOCAL_BASH_COMMAND_WRAPPERS and index + 1 < len(tokens):
            wrapped_name = tokens[index + 1].rsplit("/", 1)[-1]
            if wrapped_name in _LOCAL_BASH_CWD_COMMANDS:
                target, next_index = _next_cd_target(tokens, index + 2)
                _validate_local_bash_cwd_target(wrapped_name, target, allowed_paths, thread_data)
                index = next_index
                continue
            _validate_local_bash_root_path_args(wrapped_name, tokens, index + 2)

        if command_name not in _LOCAL_BASH_CWD_COMMANDS:
            _validate_local_bash_root_path_args(command_name, tokens, index + 1)
            index += 1
            continue

        target, next_index = _next_cd_target(tokens, index + 1)
        _validate_local_bash_cwd_target(command_name, target, allowed_paths, thread_data)
        index = next_index


def resolve_and_validate_user_data_path(path: str, thread_data: ThreadDataState) -> str:
    """Resolve a /mnt/user-data virtual path and validate it stays in bounds."""
    return _resolve_and_validate_user_data_path(path, thread_data)


def _braces_are_identifier_placeholders_only(fragment: str) -> bool:
    """Return True only if every ``{...}`` block is a single identifier placeholder.

    Identifier-only blocks (``{id}``, ``{port}``) come from REST templates and
    f-strings and are text. Bash brace expansion (``{passwd,shadow}``, ``{,.bak}``,
    ``{etc,var}``) reconstitutes real host paths at runtime, so it must NOT be
    exempted. Stray, empty, or nested braces are rejected too (each ``{``/``}``
    must belong to one balanced single-placeholder block).

    ``${VAR}`` shell variable expansion (e.g. ``/home/${USER}/.ssh/id_rsa``) also
    expands to a real host path at runtime, so a ``${`` anywhere disqualifies the
    fragment even though the inner name is identifier-shaped.
    """
    if "${" in fragment:
        return False
    blocks = _IDENTIFIER_BRACE_BLOCK_PATTERN.findall(fragment)
    # Every brace must be part of a balanced ``{...}`` block (no stray/nested braces).
    if fragment.count("{") != len(blocks) or fragment.count("}") != len(blocks):
        return False
    return all(_IDENTIFIER_PATTERN.fullmatch(inner) for inner in blocks)


def _is_non_path_literal_fragment(fragment: str) -> bool:
    """Return True if a ``/segment`` match is almost certainly text, not a path.

    The absolute-path scan runs over the raw command string, so it also matches
    ``/segment`` sequences sitting inside string literals, f-strings, and
    templates (e.g. ``python -c "print(f'/端口{port}')"`` or a REST template
    like ``/devices/{id}/port``). Non-ASCII characters and single identifier-like
    ``{placeholder}`` braces do not appear in real host filesystem paths a command
    would open, so treating such fragments as text removes those false positives.

    Bash brace expansion (``cat /etc/{passwd,shadow}``) is deliberately NOT
    exempted: it expands to plain host paths at runtime, so only braces that are
    single identifier placeholders are treated as text (see
    :func:`_braces_are_identifier_placeholders_only`).

    This guard is best-effort, not a security boundary (see
    :func:`validate_local_bash_command_paths`): plain ASCII host paths such as
    ``/etc/passwd`` contain none of these markers and are still rejected.
    """
    if any(ord(ch) > 127 for ch in fragment):
        return True
    if "{" in fragment or "}" in fragment:
        return _braces_are_identifier_placeholders_only(fragment)
    return False


def _expression_division_spans(command: str) -> list[tuple[int, int]]:
    """Verified inline-code and shell-arithmetic spans for closer division.

    A shell word ending in a closer can still construct a path, including a
    numeric filename or a variable-prefixed glob. Only simple shell arithmetic
    and wholly single-quoted Python/Node/Perl program arguments qualify. The
    existing conservative awk lexer also excludes double-quoted strings and
    ambiguous regex syntax. Python triple quotes, JavaScript comments, backticks
    and Perl alternative quoting forfeit the exemption because their lexical
    rules differ. Single-quoted ``sh/bash -c`` arguments are
    scanned as shell source, so their paths never become program expressions.
    """
    spans: list[tuple[int, int]] = []
    commands = _shell_commands_for_exemptions(command, spans)
    if commands is None:
        return []
    for name, arguments in commands:
        if len(arguments) < 2 or arguments[0].kind != "word" or arguments[1].single_quoted is None:
            continue
        option = arguments[0].text
        python = re.fullmatch(r"python(?:3(?:\.[0-9]+)?)?", name) and option == "-c"
        node = name in {"node", "nodejs"} and option in {"-e", "--eval"}
        perl = name == "perl" and re.fullmatch(r"-[alnpw]*e", option)
        shell = name in {"sh", "bash"} and option == "-c"
        start, end = arguments[1].single_quoted
        program = command[start:end]
        if shell:
            spans.extend((start + left, start + right) for left, right in _expression_division_spans(program))
        elif python or node or perl:
            if "`" in program or (python and '"""' in program) or (node and ("/*" in program or "//" in program)) or (perl and re.search(r"\b(?:q[qrxw]?|m|s|tr|y)\b", program)):
                continue
            spans.extend(_awk_program_code_spans(program, start) or [])
    return spans


def _is_expression_division_after_closer(command: str, start: int, spans: list[tuple[int, int]]) -> bool:
    """A single-segment slash after a closer must belong to verified code."""
    return start > 0 and command[start - 1] in ")]}" and _is_in_spans(start - 1, spans) and _is_in_spans(start, spans)


def validate_local_bash_command_paths(command: str, thread_data: ThreadDataState | None) -> None:
    """Validate absolute paths in local-sandbox bash commands.

    This compatibility helper checks literal paths in trusted local commands.
    Agent shell commands are handled by a separate sandbox provider.

    In local mode, commands must use virtual paths under /mnt/user-data for
    user data access. Skills paths under /mnt/skills, ACP workspace paths
    under /mnt/acp-workspace, and custom mount container paths (configured in
    config.yaml) are allowed (path-traversal checks only; write prevention
    for bash commands is not enforced here).
    A small allowlist of common system path prefixes is kept for executable
    and device references (e.g. /bin/sh, /dev/null). Quoted shell words are
    validated whole, so a space inside quotes is not treated as a new segment.
    A shell variable used as a path prefix (``$HOME/...``, ``$1/...``) or a named
    home (``~root/...``) is rejected like ``${HOME}/...`` and ``~/...``, since its
    runtime value is unknown here, except inside the single-quoted inline
    program of awk/gawk/mawk/nawk (outside awk string literals), where bash
    expands nothing and ``$NF/2`` or ``($2+$3)/2`` is field arithmetic; that
    exemption is withheld from any command that could redefine ``awk`` or
    re-read quoted text (see ``_awk_program_field_spans``);
    ``$PWD/...`` is checked like the relative path it is equivalent to.
    Outside awk programs, a single-segment match directly after ``)``, ``]``
    or ``}`` is exempt only in verified single-quoted interpreter code or
    simple shell arithmetic. Shell path construction stays checked regardless
    of whether the filename is numeric or follows a glob or substitution.
    A windows-incompatible segment still rejects a path that is not already
    stored on the host; an existing host file may be read or renamed.
    """
    if thread_data is None:
        raise SandboxRuntimeError("Thread data not available for local sandbox")

    # Block file:// URLs which bypass the absolute-path regex but allow local file exfiltration
    file_url_match = _FILE_URL_PATTERN.search(command)
    if file_url_match:
        raise PermissionError(f"Unsafe file:// URL in command: {file_url_match.group()}. Use paths under {VIRTUAL_PATH_PREFIX}. {_LOCAL_BASH_PATH_RECOVERY_GUIDANCE}")

    unsafe_paths: list[str] = []
    allowed_paths = _get_mcp_allowed_paths()
    tokens = _split_shell_tokens(command)
    _validate_local_bash_shell_tokens(command, allowed_paths, tokens, thread_data)
    path_token_occurrences = _absolute_path_token_occurrences(command, tokens)
    url_spans = _non_file_url_spans(command)

    # Inside the single-quoted program of an awk command a ``/`` after ``)``
    # is division (``($2+$3)/2``); only awk string literals, which the spans
    # leave out, can carry text to a shell. Only a single-segment match
    # (``/2``, ``/n``, ``/NR``) is exempt, so anything shaped like ``/a/b``
    # is still rejected should the scanner ever misjudge a span.
    awk_field_spans: list[tuple[int, int]] | None = None
    expression_spans: list[tuple[int, int]] | None = None
    for match in _ABSOLUTE_PATH_PATTERN.finditer(command):
        if _is_in_spans(match.start(), url_spans):
            continue
        if "/" not in match.group()[1:]:
            if awk_field_spans is None:
                awk_field_spans = _awk_program_field_spans(command)
            if _is_in_spans(match.start(), awk_field_spans):
                continue
            if expression_spans is None:
                expression_spans = _expression_division_spans(command)
            if _is_expression_division_after_closer(command, match.start(), expression_spans):
                continue
        absolute_path = match.group()
        if _is_non_path_literal_fragment(absolute_path):
            continue
        candidate = _shell_absolute_path_candidate(command, path_token_occurrences, match)
        if candidate is None:
            continue
        if _is_allowed_local_bash_absolute_path(candidate, allowed_paths, allow_system_paths=True, thread_data=thread_data):
            continue

        unsafe_paths.append(candidate)

    # A variable's value is unknown here, so its path is never allowed. The one
    # exception is ``$PWD``: ``$PWD/.venv/bin`` names the same file as the
    # relative ``.venv/bin``, which this guard already accepts, unless the
    # command rebinds ``PWD`` itself.
    # The prose exemption used above does not apply: ``$HOME/文档`` is a real
    # host directory.
    pwd_is_workspace = not _PWD_REBIND_PATTERN.search(command)
    for match in _SHELL_VARIABLE_PATH_PATTERN.finditer(command):
        if _is_in_spans(match.start(), url_spans):
            continue
        if awk_field_spans is None:
            awk_field_spans = _awk_program_field_spans(command)
        if _is_in_spans(match.start(), awk_field_spans):
            continue
        name, remainder = match.group(1), match.group(2)
        if name == "PWD" and pwd_is_workspace:
            continue
        # ``$1/1024`` and ``$1/$2`` are awk-style field arithmetic
        # (``awk '{print $1/$2}'``), not paths: standard top-level host
        # directories do not start with a digit.
        if name.isdigit() and remainder.removeprefix("$")[:1].isdigit():
            continue
        unsafe_paths.append(match.group() + remainder)

    for match in _NAMED_TILDE_PATH_PATTERN.finditer(command):
        if _is_in_spans(match.start(), url_spans):
            continue
        unsafe_paths.append(match.group())

    if unsafe_paths:
        unsafe = ", ".join(sorted(dict.fromkeys(unsafe_paths)))
        raise PermissionError(f"Unsafe absolute paths in command: {unsafe}. Use paths under {VIRTUAL_PATH_PREFIX}. {_LOCAL_BASH_PATH_RECOVERY_GUIDANCE}")


def replace_virtual_paths_in_command(command: str, thread_data: ThreadDataState | None, *, shell: str | None = None) -> str:
    """Replace /mnt/user-data virtual paths in a command string for local sandbox.

    Skills paths (/mnt/skills) and ACP workspace paths (/mnt/acp-workspace)
    are NOT replaced here — LocalSandbox._resolve_paths_in_command() resolves
    them via PathMapping at execution time, which uses the correct user_id
    from sandbox acquire. Pre-resolving with _resolve_skills_path /
    _resolve_acp_workspace_path uses get_effective_user_id() from contextvar
    which may differ from the sandbox mapping's user_id.

    Args:
        command: The command string that may contain virtual paths.
        thread_data: The thread data containing actual paths.
        shell: Local execution shell, auto-detected when omitted.

    Returns:
        The command with user-data virtual paths replaced.
    """
    result = command

    # Skills, ACP workspace, and custom mount paths are resolved by
    # LocalSandbox._resolve_paths_in_command() via PathMapping.

    # Replace user-data paths
    if VIRTUAL_PATH_PREFIX in result and thread_data is not None:
        # The segment-boundary lookahead is what keeps the virtual root from
        # matching inside a sibling that merely shares its prefix
        # (``/mnt/user-data`` inside ``/mnt/user-data-backup``). The trailing
        # group needs a ``/`` to consume anything, so without the lookahead the
        # bare root still matches and the sibling is rewritten into the thread's
        # host directory — a real path outside the mount contract. Same defect as
        # #4035 (reverse patterns) and #4053 (masking patterns), mirrored into
        # this direction. ``PATH_START_BOUNDARY`` is the left-hand counterpart:
        # the root must start a path, so an artifact URL such as
        # ``.../artifacts/mnt/user-data/outputs/x.html`` is not rewritten.
        #
        # The class mirrors ``LocalSandbox._content_pattern``'s rather than
        # ``_command_pattern``'s: a virtual root can legitimately be followed by
        # ``:`` (PATH-style concatenation) or ``,``, which the shell-oriented
        # class rejects — narrowing to it would stop translating paths that
        # translate today. ``$`` covers a command ending exactly at the root.
        #
        # The tail ends at ``:`` (like ``path_patterns._PATH_TAIL``): the
        # boundary above admits PATH-style concatenation, but a tail that ran
        # through the ``:`` swallowed every later entry of the list, leaving
        # those virtual paths unresolved in the command.
        pattern = re.compile(rf"{PATH_START_BOUNDARY}{re.escape(VIRTUAL_PATH_PREFIX)}(?=/|$|[^\w./-])(/[^\s\"';&|<>():,]*)?")

        def replace_user_data_match(match: re.Match) -> str:
            resolved = replace_virtual_path(match.group(0), thread_data).replace("\\", "/")
            if LocalSandbox._is_powershell(shell or LocalSandbox._get_shell()):
                return escape_powershell_path(match, resolved)
            return resolved

        result = pattern.sub(replace_user_data_match, result)

    return result


def get_thread_data(runtime: Runtime | None) -> ThreadDataState | None:
    """Extract thread_data from runtime state."""
    if runtime is None:
        return None
    if runtime.state is None:
        return None
    return runtime.state.get("thread_data")


def is_local_sandbox(runtime: Runtime | None) -> bool:
    """Check if the current sandbox is a local sandbox.

    Accepts both the generic id ``"local"`` (acquire with no thread context)
    and the per-thread id format ``"local:{user_id}:{thread_id}"`` produced
    by :meth:`LocalSandboxProvider.acquire` once a thread is known.
    """
    if runtime is None:
        return False
    if runtime.state is None:
        return False
    # Read-only classification: the id is only matched, so a fork-restored
    # wrapper is safe to discard here (nothing gets released on this path).
    sandbox_state, _ = unwrap_sandbox(runtime.state.get("sandbox"))
    if sandbox_state is None:
        return False
    sandbox_id = sandbox_state.get("sandbox_id")
    if not isinstance(sandbox_id, str):
        return False
    return sandbox_id == "local" or sandbox_id.startswith("local:")


def sandbox_from_runtime(runtime: Runtime | None = None) -> Sandbox:
    """Extract sandbox instance from tool runtime.

    DEPRECATED: Use ensure_sandbox_initialized() for lazy initialization support.
    This function assumes sandbox is already initialized and will raise error if not.

    Raises:
        SandboxRuntimeError: If runtime is not available or sandbox state is missing.
        SandboxNotFoundError: If sandbox with the given ID cannot be found.
    """
    if runtime is None:
        raise SandboxRuntimeError("Tool runtime not available")
    if runtime.state is None:
        raise SandboxRuntimeError("Tool runtime state not available")
    if isinstance(_resolve_runtime_thread_id(runtime), SkillSandboxScope):
        return ensure_sandbox_initialized(runtime)
    # Read-only lookup: this only resolves the provider entry, and ownership
    # (release) stays with after_agent's short-circuit on the wrapped state.
    sandbox_state, _ = unwrap_sandbox(runtime.state.get("sandbox"))
    if sandbox_state is None:
        raise SandboxRuntimeError("Sandbox state not initialized in runtime")
    sandbox_id = sandbox_state.get("sandbox_id")
    if sandbox_id is None:
        raise SandboxRuntimeError("Sandbox ID not found in state")
    sandbox = get_sandbox_provider().get(sandbox_id)
    if sandbox is None:
        raise SandboxNotFoundError(f"Sandbox with ID '{sandbox_id}' not found", sandbox_id=sandbox_id)

    if runtime.context is not None:
        runtime.context["sandbox_id"] = sandbox_id  # Ensure sandbox_id is in context for downstream use
    return sandbox


def _rollback_failed_sandbox_lookup(
    provider: SandboxProvider,
    sandbox_id: str,
    owner_id: str | None,
) -> None:
    """Undo an acquire whose active client disappeared before lookup."""
    try:
        if owner_id is not None:
            get_sandbox_lease_manager(provider).release(owner_id)
        else:
            provider.release(sandbox_id)
    except Exception:
        logger.warning(
            "Failed to roll back sandbox after post-acquire lookup failure: %s",
            sandbox_id,
            exc_info=True,
        )


async def _rollback_failed_sandbox_lookup_async(
    provider: SandboxProvider,
    sandbox_id: str,
    owner_id: str | None,
) -> None:
    """Async rollback without blocking the event loop on provider cleanup."""
    try:
        if owner_id is not None:
            await get_sandbox_lease_manager(provider).release_async(owner_id)
        else:
            await await_drained(asyncio.to_thread(provider.release, sandbox_id))
    except Exception:
        logger.warning(
            "Failed to roll back sandbox after async post-acquire lookup failure: %s",
            sandbox_id,
            exc_info=True,
        )


def _has_sandbox_grant(runtime: Runtime) -> bool:
    grant = _SANDBOX_GRANT.get()
    return grant is not None and grant.runtime is runtime and grant.owner == resolve_runtime_owner(runtime)


@contextmanager
def _share_sandbox_grant(runtime: Runtime, owner: str | None) -> Iterator[None]:
    grant = _SandboxGrant(runtime, owner)
    token = _SANDBOX_GRANT.set(grant)
    try:
        yield
    finally:
        # A child task may still hold a copy of this context after the call.
        grant.runtime = _EXPIRED_SANDBOX_GRANT
        _SANDBOX_GRANT.reset(token)


@contextmanager
def sandbox_authorization_scope(runtime: Runtime) -> Iterator[None]:
    """Authorize once for one complete synchronous sandbox tool invocation."""
    if _has_sandbox_grant(runtime):
        yield
        return

    context = runtime_authorization_context(runtime)
    authorize_sandbox_execution(context=context, app_config=safe_app_config())
    with _share_sandbox_grant(runtime, context["user_id"]):
        yield


@asynccontextmanager
async def sandbox_authorization_scope_async(runtime: Runtime) -> AsyncIterator[None]:
    """Authorize once for one complete asynchronous sandbox tool invocation."""
    if _has_sandbox_grant(runtime):
        yield
        return

    context = runtime_authorization_context(runtime)
    await authorize_sandbox_execution_async(context=context, app_config=await safe_app_config_async())
    with _share_sandbox_grant(runtime, context["user_id"]):
        yield


def _resolve_runtime_thread_id(runtime: Runtime) -> str | None:
    """Resolve the thread identity consistently for reuse and acquisition."""
    thread_id = runtime.context.get("thread_id") if runtime.context else None
    if thread_id is None:
        thread_id = runtime.config.get("configurable", {}).get("thread_id") if runtime.config else None
    return sandbox_thread_id(thread_id, runtime.context or {})


def _deferred_skill_view(runtime: Runtime) -> DeferredSkillView | None:
    view = (runtime.context or {}).get(DEFERRED_SKILL_VIEW_KEY)
    if not isinstance(view, DeferredSkillView):
        return None
    if view.scope != _resolve_runtime_thread_id(runtime) or view.user_id != resolve_runtime_user_id(runtime) or view.owner_id != sandbox_lease_owner(runtime.context):
        raise SandboxRuntimeError("The isolated sandbox scope does not match the execution")
    return view


def _publish_runtime_instance(runtime: Runtime, ref: SandboxInstanceRef, *, borrowed: bool) -> Sandbox:
    if not borrowed:
        runtime.state["sandbox"] = {"sandbox_id": ref.sandbox_id}
    if isinstance(runtime.context, MutableMapping):
        runtime.context["sandbox_id"] = ref.sandbox_id
    return ref.sandbox


def _runtime_instance_request(runtime: Runtime, thread_id: str, provider: SandboxProvider) -> tuple[str | None, str | None, bool]:
    state, borrowed = unwrap_sandbox(runtime.state.get("sandbox"))
    borrowed = borrowed and not isinstance(thread_id, SkillSandboxScope)
    return instance_lease_owner(runtime, provider), state.get("sandbox_id") if state else None, borrowed


def _unowned_instance_lookup(provider: SandboxProvider, sandbox_id: str | None, *, thread_id: str, user_id: str, borrowed: bool) -> SandboxInstanceRef | None:
    """Direct callers without a mutable execution context have no cleanup owner."""
    if sandbox_id is None:
        return None
    sandbox = provider.get(sandbox_id) if borrowed else provider.get_scoped(sandbox_id, thread_id=thread_id, user_id=user_id)
    return SandboxInstanceRef(sandbox_id, sandbox) if sandbox is not None else None


def _initialize_runtime_instance(runtime: Runtime, provider: SandboxProvider, thread_id: str) -> Sandbox:
    owner, sandbox_id, borrowed = _runtime_instance_request(runtime, thread_id, provider)
    user_id = resolve_runtime_user_id(runtime)
    if owner is None:
        ref = _unowned_instance_lookup(provider, sandbox_id, thread_id=thread_id, user_id=user_id, borrowed=borrowed)
        if ref is None or not can_reuse_cached_sandbox(provider, ref):
            ref = provider.acquire_instance(thread_id, user_id=user_id)
    else:
        manager = get_sandbox_lease_manager(provider)
        graph_owner = graph_instance_lease_owner(runtime, manager)
        if sandbox_id is None:
            ref = manager.acquire_ref(graph_owner or owner, thread_id, user_id=user_id)
        else:
            ref = manager.reuse_or_acquire_ref(graph_owner or owner, sandbox_id, thread_id=thread_id, user_id=user_id, release_on_last=not borrowed, allow_unscoped_borrow=borrowed)
        if graph_owner is not None:
            manager.retain(owner, ref, thread_id=thread_id, user_id=user_id, release_on_last=False)
    return _publish_runtime_instance(runtime, ref, borrowed=borrowed)


async def _initialize_runtime_instance_async(runtime: Runtime, provider: SandboxProvider, thread_id: str) -> Sandbox:
    owner, sandbox_id, borrowed = _runtime_instance_request(runtime, thread_id, provider)
    user_id = resolve_runtime_user_id(runtime)
    if owner is None:
        ref = _unowned_instance_lookup(provider, sandbox_id, thread_id=thread_id, user_id=user_id, borrowed=borrowed)
        if ref is None or not await can_reuse_cached_sandbox_async(provider, ref):
            ref = await provider.acquire_instance_async(thread_id, user_id=user_id)
    else:
        manager = get_sandbox_lease_manager(provider)
        graph_owner = graph_instance_lease_owner(runtime, manager)
        if sandbox_id is None:
            # A prewarm may have finished just before its generation was marked
            # suspect. Re-enter the lease fast path to verify its captured client.
            await claim_sandbox_prewarm(runtime, provider=provider)
            ref = await manager.acquire_ref_async(graph_owner or owner, thread_id, user_id=user_id)
        else:
            ref = await manager.reuse_or_acquire_ref_async(graph_owner or owner, sandbox_id, thread_id=thread_id, user_id=user_id, release_on_last=not borrowed, allow_unscoped_borrow=borrowed)
        if graph_owner is not None:
            await manager.retain_async(owner, ref, thread_id=thread_id, user_id=user_id, release_on_last=False)
    return _publish_runtime_instance(runtime, ref, borrowed=borrowed)


def ensure_sandbox_initialized(runtime: Runtime | None = None) -> Sandbox:
    """Ensure sandbox is initialized, acquiring lazily if needed.

    On first call, acquires a sandbox from the provider and stores it in runtime state.
    Subsequent calls return the existing sandbox.

    Thread-safety is guaranteed by the provider's internal locking mechanism.

    Args:
        runtime: Tool runtime containing state and context.

    Returns:
        Initialized sandbox instance.

    Raises:
        SandboxRuntimeError: If runtime is not available or thread_id is missing.
        SandboxNotFoundError: If sandbox acquisition fails.
    """
    if runtime is None:
        raise SandboxRuntimeError("Tool runtime not available")

    if runtime.state is None:
        raise SandboxRuntimeError("Tool runtime state not available")

    # Authorization is a live execution policy, not a lifetime property of a
    # sandbox id. Re-check before both reuse and acquisition so a role or policy
    # change takes effect on the next sandbox-backed tool call.
    if not _has_sandbox_grant(runtime):
        authorize_sandbox_execution(
            context=runtime_authorization_context(runtime),
            app_config=safe_app_config(),
        )

    admitted = _ADMITTED_SANDBOX.get()
    if admitted is not None and admitted[0] is runtime:
        return admitted[1]

    view = _deferred_skill_view(runtime)
    if view is not None:
        return view.initialize(runtime)

    thread_id = _resolve_runtime_thread_id(runtime)
    if thread_id is None:
        raise SandboxRuntimeError("Thread ID not available in runtime context")
    provider = get_sandbox_provider()
    if supports_instance_recovery(provider):
        return _initialize_runtime_instance(runtime, provider, thread_id)

    # Check if sandbox already exists in state. A fork-restored execution keeps
    # the wrapper so after_agent cannot park the parent's sandbox, but it still
    # binds a non-releasing holder: parent cleanup cannot close the client under
    # the child, and the child's outer fence can clean its command scope.
    sandbox_state, fork_restored = unwrap_sandbox(runtime.state.get("sandbox"))
    if sandbox_state is not None:
        sandbox_id = sandbox_state.get("sandbox_id")
        if sandbox_id is not None:
            owner_id = sandbox_lease_owner(runtime.context)
            fork_restored = fork_restored and not isinstance(thread_id, SkillSandboxScope)
            user_id = resolve_runtime_user_id(runtime)
            if owner_id is None:
                if not fork_restored:
                    scoped = provider.get_scoped(
                        sandbox_id,
                        thread_id=thread_id,
                        user_id=user_id,
                    )
                    if scoped is None:
                        sandbox_id = provider.acquire(thread_id, user_id=user_id)
            else:
                # Only the server-created fork wrapper may borrow from the parent.
                sandbox_id = get_sandbox_lease_manager(provider).reuse_or_acquire(
                    owner_id,
                    sandbox_id,
                    thread_id=thread_id,
                    user_id=user_id,
                    release_on_last=not fork_restored,
                    allow_unscoped_borrow=fork_restored,
                )
            if not fork_restored:
                runtime.state["sandbox"] = {"sandbox_id": sandbox_id}
            sandbox = provider.get(sandbox_id)
            if sandbox is not None:
                if runtime.context is not None:
                    runtime.context["sandbox_id"] = sandbox_id  # Ensure sandbox_id is in context for releasing in after_agent
                return sandbox
            # Missing thread scope or released sandbox: use the lazy path below.

    # Lazy acquisition: get thread_id and acquire sandbox
    user_id = resolve_runtime_user_id(runtime)
    owner_id = sandbox_lease_owner(runtime.context)
    if owner_id is None:
        sandbox_id = provider.acquire(thread_id, user_id=user_id)
    else:
        sandbox_id = get_sandbox_lease_manager(provider).acquire(
            owner_id,
            thread_id,
            user_id=user_id,
        )

    # Update runtime state - this persists across tool calls
    runtime.state["sandbox"] = {"sandbox_id": sandbox_id}

    # Retrieve and return the sandbox
    sandbox = provider.get(sandbox_id)
    if sandbox is None:
        _rollback_failed_sandbox_lookup(provider, sandbox_id, owner_id)
        raise SandboxNotFoundError("Sandbox not found after acquisition", sandbox_id=sandbox_id)

    if runtime.context is not None:
        runtime.context["sandbox_id"] = sandbox_id  # Ensure sandbox_id is in context for releasing in after_agent
    return sandbox


async def ensure_sandbox_initialized_async(runtime: Runtime | None = None) -> Sandbox:
    """Async counterpart to ``ensure_sandbox_initialized`` for tool runtimes.

    This keeps lazy sandbox acquisition on the async provider hook, so AIO
    sandbox startup and readiness polling do not fall back to synchronous
    ``provider.acquire()`` during async tool execution.
    """
    if runtime is None:
        raise SandboxRuntimeError("Tool runtime not available")

    if runtime.state is None:
        raise SandboxRuntimeError("Tool runtime state not available")

    # Keep the async path aligned with the sync path: persisted sandbox state
    # must not bypass a newly-revoked sandbox:execute grant.
    if not _has_sandbox_grant(runtime):
        await authorize_sandbox_execution_async(
            context=runtime_authorization_context(runtime),
            app_config=await safe_app_config_async(),
        )

    view = _deferred_skill_view(runtime)
    if view is not None:
        return await view.initialize_async(runtime)

    thread_id = _resolve_runtime_thread_id(runtime)
    if thread_id is None:
        raise SandboxRuntimeError("Thread ID not available in runtime context")
    provider = get_sandbox_provider()
    if supports_instance_recovery(provider):
        return await _initialize_runtime_instance_async(runtime, provider, thread_id)

    # Same borrowed-holder rule as the sync path above: keep the fork wrapper
    # while counting the child as an active client user.
    sandbox_state, fork_restored = unwrap_sandbox(runtime.state.get("sandbox"))
    if sandbox_state is not None:
        sandbox_id = sandbox_state.get("sandbox_id")
        if sandbox_id is not None:
            owner_id = sandbox_lease_owner(runtime.context)
            fork_restored = fork_restored and not isinstance(thread_id, SkillSandboxScope)
            user_id = resolve_runtime_user_id(runtime)
            if owner_id is None:
                if not fork_restored:
                    scoped = provider.get_scoped(
                        sandbox_id,
                        thread_id=thread_id,
                        user_id=user_id,
                    )
                    if scoped is None:
                        sandbox_id = await provider.acquire_async(thread_id, user_id=user_id)
            else:
                # Only the server-created fork wrapper may borrow from the parent.
                sandbox_id = await get_sandbox_lease_manager(provider).reuse_or_acquire_async(
                    owner_id,
                    sandbox_id,
                    thread_id=thread_id,
                    user_id=user_id,
                    release_on_last=not fork_restored,
                    allow_unscoped_borrow=fork_restored,
                )
            if not fork_restored:
                runtime.state["sandbox"] = {"sandbox_id": sandbox_id}
            sandbox = provider.get(sandbox_id)
            if sandbox is not None:
                if runtime.context is not None:
                    runtime.context["sandbox_id"] = sandbox_id
                return sandbox

    user_id = resolve_runtime_user_id(runtime)
    owner_id = sandbox_lease_owner(runtime.context)
    sandbox_id = await claim_sandbox_prewarm(runtime, provider=provider)
    if sandbox_id is None:
        if owner_id is None:
            sandbox_id = await provider.acquire_async(thread_id, user_id=user_id)
        else:
            sandbox_id = await get_sandbox_lease_manager(provider).acquire_async(
                owner_id,
                thread_id,
                user_id=user_id,
            )

    runtime.state["sandbox"] = {"sandbox_id": sandbox_id}

    sandbox = provider.get(sandbox_id)
    if sandbox is None:
        await _rollback_failed_sandbox_lookup_async(provider, sandbox_id, owner_id)
        raise SandboxNotFoundError("Sandbox not found after acquisition", sandbox_id=sandbox_id)

    if runtime.context is not None:
        runtime.context["sandbox_id"] = sandbox_id
    return sandbox


def _sandbox_capacity_result(runtime: Runtime, error: SandboxCapacityExceededError, tool_name: str | None) -> str | ToolMessage:
    reason = {
        "capacity": "The sandbox pool is busy",
        "capacity_backend": "The sandbox capacity service is unavailable",
        "capacity_initializing": "The sandbox capacity service is initializing",
        "shutdown": "The sandbox provider is shutting down",
    }.get(error.reason, "Sandbox capacity is temporarily unavailable")
    retry_after = error.retry_after_seconds
    content = f"Error: {reason}. Retry in about {retry_after:g} seconds. If the sandbox is still unavailable, tell the user to try again later."
    call_id = getattr(runtime, "tool_call_id", None)
    if not isinstance(call_id, str) or not call_id:
        return content
    return ToolMessage(
        content=content,
        name=tool_name,
        tool_call_id=call_id,
        status="error",
        additional_kwargs={
            TOOL_META_KEY: {
                "status": "error",
                "error_type": "capacity",
                "recoverable_by_model": True,
                "recommended_next_action": "retry_later",
                "retry_after_seconds": retry_after,
                "source": "tool_return",
            }
        },
    )


async def _run_sync_tool_after_async_sandbox_init(
    func: Callable[..., str | ToolMessage] | None,
    runtime: Runtime,
    *args: object,
    _error_result: Callable[[str, BaseException | None], str | ToolMessage] | None = None,
) -> str | ToolMessage:
    """Initialize lazily via async provider, then run sync tool body off-thread."""
    try:
        async with sandbox_authorization_scope_async(runtime):
            sandbox = await ensure_sandbox_initialized_async(runtime)

            if func is None:
                text = "Error: Tool implementation not available"
                return _error_result(text, None) if _error_result else text

            owner = sandbox_tool_owner(runtime)
            signal_cancel = None
            if func is bash_tool.func and owner and getattr(sandbox, "supports_command_cancellation", False):
                signal_cancel = partial(sandbox.request_command_cancel, owner)
            if supports_instance_recovery(get_initialized_sandbox_provider()):
                pin = _ADMITTED_SANDBOX.set((runtime, sandbox))
                try:
                    return await run_sync_lifecycle_operation(func, runtime, *args, _on_cancel=signal_cancel)
                finally:
                    _ADMITTED_SANDBOX.reset(pin)
            return await run_sync_lifecycle_operation(func, runtime, *args, _on_cancel=signal_cancel)
    except SandboxCapacityExceededError as e:
        # Built-in tool callbacks are named <tool name>_tool.
        tool_name = getattr(func, "__name__", "").removesuffix("_tool") or None
        return _sandbox_capacity_result(runtime, e, tool_name)
    except SandboxError as e:
        text = f"Error: {e}"
        return _error_result(text, e) if _error_result else text
    except Exception as e:
        detail = await run_sync_lifecycle_operation(_sanitize_error, e, runtime)
        text = f"Error: Unexpected error initializing sandbox: {detail}"
        return _error_result(text, e) if _error_result else text


def _execute_bash_command(
    sandbox: Sandbox,
    command: str,
    *,
    runtime: Runtime,
    env: dict[str, str] | None,
    timeout: float | None = None,
    cwd: str | None = None,
) -> str:
    """Route subagent bash calls through their isolated shell-session scope."""
    with command_owner(sandbox, sandbox_tool_owner(runtime, shell_client=sandbox)):
        if cwd is not None and isinstance(sandbox, LocalSandbox):
            return sandbox.execute_command(command, env=env, timeout=timeout, cwd=cwd)
        scope_id = sandbox_command_scope(runtime.context)
        scoped_execute = getattr(sandbox, "execute_command_in_scope", None)
        if scope_id is not None and callable(scoped_execute):
            return scoped_execute(
                command,
                env=env,
                timeout=timeout,
                scope_id=scope_id,
            )
        # Keep duck-typed custom providers and test doubles compatible: the scoped
        # method is an additive Sandbox API, and ordinary/lead executions retain
        # the original execute_command path.
        return sandbox.execute_command(command, env=env, timeout=timeout)


def ensure_thread_directories_exist(runtime: Runtime | None) -> None:
    """Ensure thread data directories (workspace, uploads, outputs) exist.

    This function is called lazily when any sandbox tool is first used.
    For local sandbox, it creates the directories on the filesystem.
    For other sandboxes (like aio), directories are already mounted in the container.

    Args:
        runtime: Tool runtime containing state and context.
    """
    if runtime is None:
        return

    # Only create directories for local sandbox
    if not is_local_sandbox(runtime):
        return

    thread_data = get_thread_data(runtime)
    if thread_data is None:
        return

    # Check if directories have already been created
    if runtime.state.get("thread_directories_created"):
        return

    # Create the three directories
    import os

    for key in ["workspace_path", "uploads_path", "outputs_path"]:
        path = thread_data.get(key)
        if path:
            os.makedirs(path, exist_ok=True)

    # Mark as created to avoid redundant operations
    runtime.state["thread_directories_created"] = True


_SECRET_REDACTION = "[redacted]"

# Values shorter than this are not redacted from bash output. A short secret
# value (a 2-char region code, a numeric id, a PIN) would otherwise shred
# unrelated bytes of tool output — exit codes, timestamps, sizes, paths —
# corrupting the result the model reads back. The redaction of a value this
# short is more likely noise than genuine leak protection; the secret is still
# injected into the subprocess, only the output mask skips it.
_MIN_MASK_LENGTH = 8


def mask_secret_values(output: str, injected_env: dict[str, str] | None) -> str:
    """Redact injected secret values from bash output before it re-enters context.

    Skill scripts receive request-scoped secrets as env vars (#3861). If a script
    echoes one (debugging, ``set -x``, an error dump), the value would otherwise
    flow into the tool result — and thus into the prompt and the trace. This is
    the skill-specific fifth leak surface (the bash tool returns subprocess stdout,
    unlike MCP tools). Replace each non-empty secret value with a redaction marker.
    Longest values first so a value that is a substring of another is not partially
    revealed. Values shorter than ``_MIN_MASK_LENGTH`` are skipped — a redacted
    3-char token is more likely to corrupt unrelated output than to protect a
    real secret.
    """
    if not injected_env or not output:
        return output
    for value in sorted((v for v in injected_env.values() if v and len(v) >= _MIN_MASK_LENGTH), key=len, reverse=True):
        output = output.replace(value, _SECRET_REDACTION)
    return output


#: Providers append the shell's authoritative exit marker at the very end of
#: failing output (local ``Exit Code: N`` incl. timeout 124; remote
#: ``Command exited with code N`` when output was empty). Truncation must
#: never cut it away — evidence consumers (acceptance checklist) parse the
#: marker to recover the actual shell status.
_BASH_EXIT_MARKER_TAIL_RE = re.compile(r"(?:\nExit Code: -?\d+|\n?Command exited with code -?\d+)\s*$")

#: Floor for the bash output limit: the longest exit marker
#: (``Command exited with code -128``) is 30 chars, so any smaller configured
#: limit is raised to keep a failing command's marker preservable. The config
#: accepts any nonnegative value; below this floor truncation would destroy
#: the failure evidence it exists to measure.
_BASH_OUTPUT_MIN_LIMIT_CHARS = 32


def _truncate_bash_output(output: str, max_chars: int) -> str:
    """Middle-truncate bash output, preserving head and tail (50/50 split).

    bash output may have errors at either end (stderr/stdout ordering is
    non-deterministic), so both ends are preserved equally. A trailing
    shell exit marker is always preserved (see
    ``_BASH_EXIT_MARKER_TAIL_RE``): its budget comes out of the tail, not
    out of the status evidence.

    The returned string (including the truncation marker) is no longer than
    the EFFECTIVE limit, ``max(max_chars, _BASH_OUTPUT_MIN_LIMIT_CHARS)`` —
    the 32-char floor is applied before anything else (even when the output
    carries no exit marker) so a trailing marker always stays preservable,
    meaning a configured limit in 1..31 yields up to 32 chars. Pass
    max_chars=0 to disable truncation and return the full output unchanged.
    """
    if max_chars == 0:
        return output
    # Clamp the effective limit to the marker-preserving floor (see
    # ``_BASH_OUTPUT_MIN_LIMIT_CHARS``): a configured limit smaller than the
    # exit marker would silently discard failure status.
    max_chars = max(max_chars, _BASH_OUTPUT_MIN_LIMIT_CHARS)
    if len(output) <= max_chars:
        return output
    preserved = ""
    marker_match = _BASH_EXIT_MARKER_TAIL_RE.search(output)
    if marker_match is not None and len(marker_match.group(0)) < max_chars:
        preserved = marker_match.group(0)
        output = output[: marker_match.start()]
        max_chars -= len(preserved)
        if len(output) <= max_chars:
            return output + preserved
    total_len = len(output)
    # Compute the exact worst-case marker length: skipped chars is at most
    # total_len, so this is a tight upper bound.
    marker_max_len = len(f"\n... [middle truncated: {total_len} chars skipped] ...\n")
    kept = max(0, max_chars - marker_max_len)
    if kept == 0:
        return output[:max_chars] + preserved
    head_len = kept // 2
    tail_len = kept - head_len
    skipped = total_len - kept
    marker = f"\n... [middle truncated: {skipped} chars skipped] ...\n"
    return f"{output[:head_len]}{marker}{output[-tail_len:] if tail_len > 0 else ''}" + preserved


# A read_file cut prefers the last line boundary before the limit, so the model
# never sees a partial line that reads as complete and the marker can name the
# exact next ``start_line``. When the partial line at the cut is longer than
# this, dropping it would throw away most of the budget (minified sources,
# one-line JSON), so the cut stays at the character limit and the marker names
# the line it fell inside instead.
_READ_FILE_LINE_CUT_SLACK = 4096


def _read_file_truncation_marker(
    *,
    line_offset: int,
    shown_lines: int,
    total_lines: int,
    kept: int,
    total: int,
    inside_line: int | None,
    continuation: str,
    ends_at_eof: bool = True,
    next_column: int | None = None,
) -> str:
    """Marker appended to a truncated read_file result.

    Line numbers are file line numbers: ``line_offset`` is the number of file
    lines before the first line of ``output`` (``start_line - 1`` for a ranged
    read), so a continuation named here can be passed straight back to
    ``read_file``. ``inside_line`` is None when the kept text ends on a line
    boundary; otherwise it is the 1-based line of ``output`` the cut fell in
    and ``continuation`` says how to go on from there. An intra-line continuation
    names the first unread code point as ``next_column``.
    ``ends_at_eof`` is False when ``output`` is a bounded slice that
    may stop before the end of the file, so a line after its last line can
    still be named after reading the rest of that line.
    """
    first = line_offset + 1
    span = f"of {total_lines}" if line_offset == 0 else f"of {first}-{line_offset + total_lines}"
    if inside_line is None:
        shown = f"first {shown_lines}" if line_offset == 0 else f"lines {first}-{line_offset + shown_lines}"
        return f"{READ_FILE_TRUNCATION_PREFIX} showing {shown} {span} lines ({kept} of {total} chars). Continue with start_line={line_offset + shown_lines + 1}, or use start_line/end_line to read a specific range] ..."
    line = line_offset + inside_line
    head = f"\n{READ_FILE_TRUNCATION_PREFIX} showing first {kept} of {total} chars, cut inside line {line} {span} lines"
    if continuation == "next":
        return f"{head}. Continue with start_line={line}, or use start_line/end_line to read a specific range] ..."
    if continuation == "whole_line":
        # The line is longer than a read that also has to carry a marker, but
        # a read of that line alone comes back whole. After the last line of a
        # read that reached the end of the file there is nothing to name; a
        # bounded slice may stop mid-file, and a read one past the end only
        # answers that the line does not exist.
        after = f", then continue with start_line={line + 1}" if inside_line < total_lines or not ends_at_eof else ""
        return f"{head}. Read that line whole with start_line={line}, end_line={line}{after}] ..."
    after = ""
    if inside_line < total_lines:
        after = f". After finishing this line, continue with start_line={line + 1}, keeping any original end_line"
    elif not ends_at_eof:
        after = f". To read beyond this range, use start_line={line + 1}"
    return f"{head}. Continue with start_line={line}, end_line={line}, start_column={next_column}{after}] ..."


# Digits assumed when estimating the marker a follow-up read will carry. The
# follow-up may span more of the file than the current read did, so its counts
# are unknown here; over-reserving by a few characters only makes the "fits a
# fresh read" decision more cautious.
_READ_FILE_PESSIMISTIC_COUNT = 999_999_999


def _read_file_marker_reserve(*, line_offset: int, total_lines: int, total: int, start_column: int = 1, ends_at_eof: bool = True) -> int:
    """Longest marker any form can produce for these bounds (every field at its maximum)."""
    column_form = dict(shown_lines=0, continuation="column", next_column=start_column + total)
    forms = [
        dict(shown_lines=total_lines, inside_line=None, continuation="next"),
        dict(shown_lines=0, inside_line=total_lines, continuation="next"),
        dict(shown_lines=0, inside_line=total_lines, continuation="whole_line"),
        dict(column_form, inside_line=total_lines),
    ]
    if total_lines > 1:
        # The penultimate line includes the instruction for the next line.
        forms.append(dict(column_form, inside_line=total_lines - 1))
    return max(len(_read_file_truncation_marker(line_offset=line_offset, total_lines=total_lines, kept=total, total=total, ends_at_eof=ends_at_eof, **form)) for form in forms)


# Report the cut even when the budget cannot hold text and a continuation.
_READ_FILE_TINY_BUDGET_MARKER = READ_FILE_TRUNCATION_PREFIX + " {total} chars exceed the {max_chars}-char read limit] ..."
_READ_FILE_RANGE_BUDGET_MARKER = READ_FILE_TRUNCATION_PREFIX + " {total} chars exceed the {max_chars}-char read limit. Use start_line/end_line to read a smaller range] ..."


def _truncate_read_file_output(output: str, max_chars: int, *, line_offset: int = 0, joined_lines: bool = False, ends_at_eof: bool = True, start_column: int = 1) -> str:
    """Head-truncate read_file output, preserving the beginning of the file.

    Source code and documents are read top-to-bottom; the head contains the
    most context (imports, class definitions, function signatures).

    The cut lands on the last line boundary the budget allows, so the kept
    text ends with a complete line and the marker names the next
    ``start_line`` in file line numbers (``line_offset`` is the number of file
    lines before ``output``, i.e. ``start_line - 1`` of a ranged read;
    ``joined_lines`` says the output is a provider slice of lines joined with
    newlines, where a trailing newline is an empty last line rather than a
    line terminator; ``ends_at_eof`` is False for a slice bounded by an
    ``end_line`` that may stop before the end of the file). Only when the
    line at the cut is longer than
    ``_READ_FILE_LINE_CUT_SLACK`` does
    the cut stay at the character limit; the marker then names the line it
    fell inside and a continuation that is guaranteed to make progress: a
    read from that line when the whole line fits such a read, a single-line
    read when only the line alone fits, and a column continuation when the
    line takes more than one page. ``start_column`` is the first column of
    ``output`` for a page within a single line.

    The returned string (including the truncation marker) is guaranteed to be
    no longer than max_chars characters. Pass max_chars=0 to disable truncation
    and return the full output unchanged.
    """
    if max_chars == 0:
        return output
    if len(output) <= max_chars:
        return output
    total = len(output)
    total_lines = output.count("\n") + (1 if joined_lines or not output.endswith("\n") else 0)
    # Reserve the longest marker plus one character, so a newline sitting
    # exactly at the budget can still be kept as a complete line.
    reserve = _read_file_marker_reserve(line_offset=line_offset, total_lines=total_lines, total=total, start_column=start_column, ends_at_eof=ends_at_eof)
    # Test a one-character cut when the conservative reserve uses up the budget.
    kept = max(1, max_chars - reserve - 1)
    boundary = output.rfind("\n", 0, kept + 1)
    continuation = "next"
    if boundary != -1 and kept - (boundary + 1) <= _READ_FILE_LINE_CUT_SLACK:
        kept = boundary + 1
        shown_lines = output.count("\n", 0, kept)
        marker = _read_file_truncation_marker(line_offset=line_offset, shown_lines=shown_lines, total_lines=total_lines, kept=kept, total=total, inside_line=None, continuation="next")
    else:
        line_start = boundary + 1
        line_end = output.find("\n", kept)
        if line_end == -1:
            line_end = total
        if not joined_lines:
            # Match ranged reads without copying a potentially oversized line.
            while output.endswith("\r", line_start, line_end):
                chunk_start = max(line_start, line_end - 4096)
                line_end = chunk_start + len(output[chunk_start:line_end].rstrip("\r"))
        line_len = line_end - line_start
        inside_line = output.count("\n", 0, kept) + 1
        # A later read from this line may need a marker with larger counts.
        next_kept = max_chars - _read_file_marker_reserve(line_offset=line_offset + inside_line - 1, total_lines=_READ_FILE_PESSIMISTIC_COUNT, total=_READ_FILE_PESSIMISTIC_COUNT) - 1
        next_column = None
        if line_len <= next_kept:
            continuation = "next"
        elif line_len <= max_chars:
            continuation = "whole_line"
        else:
            continuation = "column"
            next_column = start_column + kept - line_start
        marker = _read_file_truncation_marker(
            line_offset=line_offset,
            shown_lines=0,
            total_lines=total_lines,
            kept=kept,
            total=total,
            inside_line=inside_line,
            continuation=continuation,
            ends_at_eof=ends_at_eof,
            next_column=next_column,
        )
        if continuation == "column" and (kept == 1 or kept + len(marker) > max_chars):
            line = line_offset + inside_line
            prefix = f"\n{READ_FILE_TRUNCATION_PREFIX} Use start_line={line}, end_line={line}, start_column="
            after = ""
            if inside_line < total_lines:
                after = f". After the line, use start_line={line + 1} and any original end_line"
            elif not ends_at_eof:
                after = f". To read beyond this range, use start_line={line + 1}"
            suffix = "] ..."
            # Every page must have room for the column even when it gains a digit.
            column_width = len(str(start_column + line_len - 1))
            compact_kept = max_chars - len(prefix) - len(after) - len(suffix) - column_width
            if inside_line == total_lines and compact_kept <= line_start:
                # The column takes priority over a hint outside the requested range.
                compact_kept += len(after)
                after = ""
            if compact_kept > line_start:
                next_column = start_column + compact_kept - line_start
                return f"{output[:compact_kept]}{prefix}{next_column}{after}{suffix}"
    if kept + len(marker) <= max_chars:
        return f"{output[:kept]}{marker}"
    if continuation != "column":
        range_hint = _READ_FILE_RANGE_BUDGET_MARKER.format(total=total, max_chars=max_chars)
        if len(range_hint) <= max_chars:
            return range_hint
    return _READ_FILE_TINY_BUDGET_MARKER.format(total=total, max_chars=max_chars)[:max_chars]


def _truncate_ls_output(output: str, max_chars: int) -> str:
    """Head-truncate ls output, preserving the beginning of the listing.

    Directory listings are read top-to-bottom; the head shows the most
    relevant structure.

    The returned string (including the truncation marker) is guaranteed to be
    no longer than max_chars characters. Pass max_chars=0 to disable truncation
    and return the full output unchanged.
    """
    if max_chars == 0:
        return output
    if len(output) <= max_chars:
        return output
    total = len(output)
    marker_max_len = len(f"\n... [truncated: showing first {total} of {total} chars. Use a more specific path to see fewer results] ...")
    kept = max(0, max_chars - marker_max_len)
    if kept == 0:
        return output[:max_chars]
    marker = f"\n... [truncated: showing first {kept} of {total} chars. Use a more specific path to see fewer results] ..."
    return f"{output[:kept]}{marker}"


# Fixed env var exposing the IM-channel platform user id (Feishu open_id,
# Slack Uxxx, ...) to sandbox commands, so skills can act on the current end
# user's channel identity (#3914). An identifier, not a secret.
CHANNEL_USER_ID_ENV = "DEERFLOW_CHANNEL_USER_ID"

_CHANNEL_USER_ID_CONTEXT_KEY = "channel_user_id"

# Gateway accepts this identity only from internally authenticated channel
# requests, but embedded runtimes can still construct context directly. Bound
# the value defensively: real platform ids are tens of chars; anything past
# this is corrupt and must not bloat every sandbox command string.
_CHANNEL_USER_ID_MAX_LEN = 256

# Fixed env var exposing the authenticated DeerFlow user id to sandbox
# commands, so skill scripts and the subprocesses they launch can scope their
# work to the current user instead of guessing or hard-coding (#3919). An
# identifier, not a secret.
USER_ID_ENV = "DEERFLOW_USER_ID"

# Same defensive bound as the channel identity: a real user id is short
# (``make_safe_user_id`` output), so anything past this is corrupt and must not
# bloat every sandbox command string.
_USER_ID_MAX_LEN = 256


def _channel_identity_prefix(runtime: Runtime) -> str | None:
    """Build the command prefix that sets or clears the channel-user-id env var.

    Returns ``None`` for a non-IM run (no ``channel_user_id`` key in context) so
    the command is left untouched. For an IM run the prefix is always emitted:

    - valid id (non-empty str within the length cap) → ``export VAR=<quoted>; ``
    - unusable id (empty / non-str / over the cap) → ``unset VAR; ``

    The id deliberately rides the command string instead of the
    ``execute_command(env=...)`` channel: a non-empty ``env`` switches
    ``AioSandbox`` to the ``bash.exec`` API (fresh session per call, image
    >= 1.9.3 required), which is reserved for request-scoped secrets. Emitting an
    explicit ``export``-or-``unset`` on every IM command makes per-call identity
    correct **without depending on the AIO shell's session semantics**: the AIO
    no-env path reuses a persistent shell session (the reason for the class lock,
    #1433), so a bare command could otherwise resolve a stale value exported by
    an earlier sender in a shared group-chat sandbox. The ``unset`` closes the
    window the length/type guard would otherwise open — a sender whose id is
    dropped inherits the previous sender's value. Values are identifiers, not
    secrets, so keeping them in the audit-visible command string is fine.
    """
    context = getattr(runtime, "context", None)
    if not isinstance(context, dict) or _CHANNEL_USER_ID_CONTEXT_KEY not in context:
        return None
    channel_user_id = context.get(_CHANNEL_USER_ID_CONTEXT_KEY)
    if isinstance(channel_user_id, str) and 0 < len(channel_user_id) <= _CHANNEL_USER_ID_MAX_LEN:
        return f"export {CHANNEL_USER_ID_ENV}={shlex.quote(channel_user_id)}; "
    return f"unset {CHANNEL_USER_ID_ENV}; "


def _resolved_user_id(runtime: Runtime) -> str | None:
    """Return the effective user id when it is publishable, else ``None``.

    ``resolve_runtime_user_id`` is the authorization-grade source (see its
    docstring): server-owned for external callers, channel-authenticated for
    internal ones. The guards are the same defensive bound the channel identity
    uses — a real id is short (``make_safe_user_id`` output), so an empty /
    non-str / over-cap value is corrupt and must not reach a command.
    """
    user_id = resolve_runtime_user_id(runtime)
    if isinstance(user_id, str) and 0 < len(user_id) <= _USER_ID_MAX_LEN:
        return user_id
    return None


def _user_identity_prefix(runtime: Runtime) -> str:
    """Build the command prefix that publishes the effective user id to bash.

    Unlike :func:`_channel_identity_prefix`, this always returns a prefix.
    ``resolve_runtime_user_id`` falls back to ``DEFAULT_USER_ID``, so there is
    no "not applicable" run: every command is attributable to a user. Stating
    the value on every command is also what keeps a skill script correct
    regardless of what an earlier command exported into a reused shell session
    — the same per-call discipline the channel identity needs.

    - usable id (non-empty str within the length cap) → ``export VAR=<quoted>; ``
    - unusable id (empty / non-str / over the cap) → ``unset VAR; ``

    The id deliberately rides the command string instead of the
    ``execute_command(env=...)`` channel: a non-empty ``env`` switches
    ``AioSandbox`` to the ``bash.exec`` API (fresh session per call, image
    >= 1.9.3 required), which is reserved for request-scoped secrets. The value
    is an identifier, not a secret, so keeping it in the audit-visible command
    string is fine.

    **Informational, not authenticated identity.** The exported shell variable
    is a convenience for skill scripts — exactly like
    ``DEERFLOW_CHANNEL_USER_ID`` — not a credential and not proof of who is
    acting. Any bash command can overwrite its own environment, and anything the
    command sources or launches (such as a dependency or shell startup file) can silently re-export a different id before a skill's
    scoping logic reads it; only the outer prefix on the *next* ``bash_tool``
    call re-asserts the true value. Skills that need user-scoped *authorization*
    must resolve the identity server-side via ``resolve_runtime_user_id`` rather
    than trusting this variable.
    """
    user_id = _resolved_user_id(runtime)
    if user_id is not None:
        return f"export {USER_ID_ENV}={shlex.quote(user_id)}; "
    return f"unset {USER_ID_ENV}; "


_LARK_CLI_COMMAND_RE = re.compile(r"(?<![A-Za-z0-9_.-])lark-cli(?![A-Za-z0-9_.-])")


def _lark_cli_env_from_runtime(runtime: Runtime, command: str, *, sandbox_paths: bool, sandbox: Sandbox | None = None) -> dict[str, str] | None:
    """Expose Settings-page Lark auth to sandbox ``lark-cli`` commands.

    Settings authorizes ``lark-cli`` under DeerFlow's per-user integration
    config/data directories. Agent conversations invoke ``lark-cli`` through the
    sandbox, so lark commands must receive those same directories or they see an
    unrelated unauthenticated profile. Keep this scoped to commands that
    actually call ``lark-cli`` so ordinary bash calls do not switch AIO into the
    env-bearing execution path.

    In broker mode (Pattern B, issue #4338) a sidecar owns the credentials, so
    the overlay carries only the broker URL + runtime PATH — the config/data
    directories are never injected into the sandbox.
    """
    if not _LARK_CLI_COMMAND_RE.search(command):
        return None
    from deerflow.integrations.lark_cli import lark_cli_env_overlay

    broker = getattr(sandbox, "lark_cli_broker", None) if sandbox_paths else False
    if broker is None:
        raise RuntimeError("Sandbox Lark broker mode is unverified; refusing to execute lark-cli")
    return lark_cli_env_overlay(resolve_runtime_user_id(runtime), sandbox_paths=sandbox_paths, broker=broker)


@tool("bash", parse_docstring=True)
def bash_tool(runtime: Runtime, command: str, description: str = "") -> str | ToolMessage:
    """Execute a bash command in the configured isolated sandbox.


    - Use `python` to run Python code.
    - Prefer a thread-local virtual environment in `/mnt/user-data/workspace/.venv`.
    - Use `python -m pip` (inside the virtual environment) to install Python packages.
    - To start a long-lived process such as a web server, ALWAYS run it in the background with its
      output redirected, e.g. `your-command > /mnt/user-data/workspace/server.log 2>&1 &`, then check
      the log file or poll the port. A long-lived process run in the foreground blocks the turn until
      it is killed at the command timeout.

    Args:
        command: The bash command to execute. Always use absolute paths for files and directories.
        description: Optional short explanation of this command shown in the UI.
    """
    redaction_env = None
    try:
        sandbox = ensure_sandbox_initialized(runtime)
        if isinstance(sandbox, LocalSandbox) or is_local_sandbox(runtime):
            return f"Error: {LOCAL_HOST_BASH_DISABLED_MESSAGE}"
        # Only the active skill's explicitly resolved secrets belong here.
        injected_env = read_active_secrets(getattr(runtime, "context", None)) or None
        identity_prefix = _channel_identity_prefix(runtime)
        user_prefix = _user_identity_prefix(runtime)
        lark_cli_env = _lark_cli_env_from_runtime(runtime, command, sandbox_paths=True, sandbox=sandbox)
        if lark_cli_env:
            injected_env = {**(injected_env or {}), **lark_cli_env}
        redaction_env = injected_env
        ensure_thread_directories_exist(runtime)
        command = f"cd {VIRTUAL_PATH_PREFIX}/workspace; {command}"
        command = user_prefix + (identity_prefix or "") + command
        try:
            from deerflow.config.app_config import get_app_config

            sandbox_cfg = get_app_config().sandbox
            max_chars = sandbox_cfg.bash_output_max_chars if sandbox_cfg else 20000
            command_timeout = sandbox_cfg.bash_command_timeout if sandbox_cfg else None
        except Exception:
            max_chars = 20000
            command_timeout = None
        output = _execute_bash_command(
            sandbox,
            command,
            runtime=runtime,
            env=injected_env,
            timeout=command_timeout,
        )
        content = _truncate_bash_output(mask_secret_values(output, injected_env), max_chars)
        return _bash_command_result(runtime, output, content)
    except SandboxCapacityExceededError as e:
        return _sandbox_capacity_result(runtime, e, "bash")
    except SandboxError as e:
        return mask_secret_values(f"Error: {e}", redaction_env)
    except PermissionError as e:
        return mask_secret_values(f"Error: {e}", redaction_env)
    except Exception as e:
        return mask_secret_values(f"Error: Unexpected error executing command: {_sanitize_error(e, runtime)}", redaction_env)


def _bash_command_result(runtime: Runtime, output: str, content: str) -> str | ToolMessage:
    """Stamp provider execution state before stdout can be interpreted as an error."""
    call_id = getattr(runtime, "tool_call_id", None)
    if not isinstance(output, CommandOutput) or not isinstance(call_id, str) or not call_id:
        # Legacy providers retain their existing error envelopes; direct Python
        # callers without a tool-call ID retain their string return contract.
        return content
    status = "error" if output.exit_code != 0 else "success"
    return ToolMessage(
        content=content,
        name="bash",
        tool_call_id=call_id,
        status=status,
        additional_kwargs={
            "deerflow_tool_meta": {
                "status": status,
                "exit_code": output.exit_code,
                "error_type": "unknown" if status == "error" else None,
                "recoverable_by_model": True,
                "recommended_next_action": "try_alternative" if status == "error" else "continue",
                "source": "tool_return",
            }
        },
    )


async def _bash_tool_async(runtime: Runtime, command: str, description: str = "") -> str | ToolMessage:
    return await _run_sync_tool_after_async_sandbox_init(bash_tool.func, runtime, command, description)


bash_tool.coroutine = _bash_tool_async


@tool("ls", parse_docstring=True)
def ls_tool(runtime: Runtime, path: str, description: str = "") -> str | ToolMessage:
    """List the contents of a directory up to 2 levels deep in tree format.

    Args:
        path: The **absolute** path to the directory to list.
        description: Optional short explanation of this listing shown in the UI.
    """
    try:
        user_id = resolve_runtime_user_id(runtime)
        # Block access to disabled skill directories
        if _is_disabled_skill_path(path, user_id=user_id):
            skill_name = _extract_skill_name_from_skills_path(path) or "unknown"
            return f"Error: Skill '{skill_name}' is disabled. Access to its files is blocked. Enable the skill in settings before using it."
        sandbox = ensure_sandbox_initialized(runtime)
        ensure_thread_directories_exist(runtime)
        requested_path = path
        thread_data = None
        user_data_dirs = None
        if is_local_sandbox(runtime):
            thread_data = get_thread_data(runtime)
            validate_local_tool_path(path, thread_data, read_only=True)
            if _is_skills_path(path) or _is_acp_workspace_path(path):
                # Skills and ACP workspace paths are resolved by the sandbox's
                # PathMapping (which uses the user_id from acquire time), not
                # by _resolve_skills_path / _resolve_acp_workspace_path (which
                # use get_effective_user_id() from contextvar and may differ
                # from the sandbox mapping's user_id).
                pass
            elif not _is_custom_mount_path(path):
                user_data_dirs = _user_data_root_dirs(path, thread_data)
                if user_data_dirs is None:
                    path = _resolve_and_validate_user_data_path(path, thread_data)
            # Custom mount paths and skills/ACP paths are resolved by LocalSandbox._resolve_path()
        children = _list_user_data_root(sandbox, user_data_dirs) if user_data_dirs is not None else sandbox.list_dir(path)
        if not children:
            return "(empty)"
        output = "\n".join(children)
        if thread_data is not None:
            output = mask_local_paths_in_output(output, thread_data)
        # The gate above only covers `path` itself; the listing descends into
        # children, so a root above a disabled skill still exposes its files.
        entries = _drop_disabled_skill_paths(output.splitlines(), user_id=user_id, sandbox=sandbox)
        if not entries:
            return "(empty)"
        output = "\n".join(entries)
        try:
            from deerflow.config.app_config import get_app_config

            sandbox_cfg = get_app_config().sandbox
            max_chars = sandbox_cfg.ls_output_max_chars if sandbox_cfg else 20000
        except Exception:
            max_chars = 20000
        return _truncate_ls_output(output, max_chars)
    except SandboxCapacityExceededError as e:
        return _sandbox_capacity_result(runtime, e, "ls")
    except SandboxError as e:
        return f"Error: {e}"
    except FileNotFoundError:
        return f"Error: Directory not found: {requested_path}"
    except PermissionError as e:
        detail = _sanitize_error(e, runtime) if e.filename is not None else requested_path
        return f"Error: Permission denied: {detail}"
    except Exception as e:
        return f"Error: Unexpected error listing directory: {_sanitize_error(e, runtime)}"


async def _ls_tool_async(runtime: Runtime, path: str, description: str = "") -> str | ToolMessage:
    return await _run_sync_tool_after_async_sandbox_init(ls_tool.func, runtime, path, description)


ls_tool.coroutine = _ls_tool_async


@tool("glob", parse_docstring=True)
def glob_tool(
    runtime: Runtime,
    pattern: str,
    path: str,
    description: str = "",
    include_dirs: bool = False,
    max_results: int = _DEFAULT_GLOB_MAX_RESULTS,
) -> str | ToolMessage:
    """Find files or directories that match a glob pattern under a root directory.

    Args:
        pattern: The glob pattern to match relative to the root path, for example `**/*.py`.
        path: The **absolute** root directory to search under.
        description: Optional short explanation of this search shown in the UI.
        include_dirs: Whether matching directories should also be returned. Default is False.
        max_results: Maximum number of paths to return. Default is 200.
    """
    try:
        user_id = resolve_runtime_user_id(runtime)
        # Block access to disabled skill directories
        if _is_disabled_skill_path(path, user_id=user_id):
            skill_name = _extract_skill_name_from_skills_path(path) or "unknown"
            return f"Error: Skill '{skill_name}' is disabled. Access to its files is blocked. Enable the skill in settings before using it."
        sandbox = ensure_sandbox_initialized(runtime)
        ensure_thread_directories_exist(runtime)
        requested_path = path
        effective_max_results = _resolve_max_results(
            "glob",
            max_results,
            default=_DEFAULT_GLOB_MAX_RESULTS,
            upper_bound=_MAX_GLOB_MAX_RESULTS,
        )
        thread_data = None
        if is_local_sandbox(runtime):
            thread_data = get_thread_data(runtime)
            if thread_data is None:
                raise SandboxRuntimeError("Thread data not available for local sandbox")
            path = _resolve_local_read_path(path, thread_data)
        matches, truncated = sandbox.glob(path, pattern, include_dirs=include_dirs, max_results=effective_max_results)
        if thread_data is not None:
            matches = [mask_local_paths_in_output(match, thread_data) for match in matches]
        # The gate above only covers `path` itself; the search descends into it,
        # so a root above a disabled skill still surfaces its files.
        matches = _drop_disabled_skill_paths(matches, user_id=user_id, sandbox=sandbox)
        return _format_glob_results(requested_path, matches, truncated)
    except SandboxCapacityExceededError as e:
        return _sandbox_capacity_result(runtime, e, "glob")
    except SandboxError as e:
        return f"Error: {e}"
    except FileNotFoundError:
        return f"Error: Directory not found: {requested_path}"
    except NotADirectoryError:
        return f"Error: Path is not a directory: {requested_path}"
    except PermissionError as e:
        detail = _sanitize_error(e, runtime) if e.filename is not None else requested_path
        return f"Error: Permission denied: {detail}"
    except Exception as e:
        return f"Error: Unexpected error searching paths: {_sanitize_error(e, runtime)}"


async def _glob_tool_async(
    runtime: Runtime,
    pattern: str,
    path: str,
    description: str = "",
    include_dirs: bool = False,
    max_results: int = _DEFAULT_GLOB_MAX_RESULTS,
) -> str | ToolMessage:
    return await _run_sync_tool_after_async_sandbox_init(
        glob_tool.func,
        runtime,
        pattern,
        path,
        description,
        include_dirs,
        max_results,
    )


glob_tool.coroutine = _glob_tool_async


@tool("grep", parse_docstring=True)
def grep_tool(
    runtime: Runtime,
    pattern: str,
    path: str,
    description: str = "",
    glob: str | None = None,
    literal: bool = False,
    case_sensitive: bool = False,
    max_results: int = _DEFAULT_GREP_MAX_RESULTS,
) -> str | ToolMessage:
    """Search for matching lines inside a text file or files under a root directory.

    Args:
        pattern: The string or regex pattern to search for.
        path: The **absolute** file or root directory to search. Naming a file
            searches it at any size; a directory walk skips files over 1 MB.
        description: Optional short explanation of this search shown in the UI.
        glob: Optional glob filter for candidate files, for example `**/*.py`.
        literal: Whether to treat `pattern` as a plain string. Default is False.
        case_sensitive: Whether matching is case-sensitive. Default is False.
        max_results: Maximum number of matching lines to return. Default is 100.
    """
    try:
        user_id = resolve_runtime_user_id(runtime)
        # Block access to disabled skill directories
        if _is_disabled_skill_path(path, user_id=user_id):
            skill_name = _extract_skill_name_from_skills_path(path) or "unknown"
            return f"Error: Skill '{skill_name}' is disabled. Access to its files is blocked. Enable the skill in settings before using it."
        sandbox = ensure_sandbox_initialized(runtime)
        ensure_thread_directories_exist(runtime)
        requested_path = path
        effective_max_results = _resolve_max_results(
            "grep",
            max_results,
            default=_DEFAULT_GREP_MAX_RESULTS,
            upper_bound=_MAX_GREP_MAX_RESULTS,
        )
        thread_data = None
        if is_local_sandbox(runtime):
            thread_data = get_thread_data(runtime)
            if thread_data is None:
                raise SandboxRuntimeError("Thread data not available for local sandbox")
            path = _resolve_local_read_path(path, thread_data)
        # Overrides may implement only the public Sandbox.grep signature.
        grep = sandbox.grep
        uses_local_grep = getattr(grep, "__func__", None) is LocalSandbox.grep
        # Skill trees may include disabled descendants whose counts must stay hidden.
        coverage = GrepCoverage() if uses_local_grep and not _is_skills_path(normalize_sandbox_path(requested_path)) else None
        matches, truncated = grep(
            path,
            pattern,
            glob=glob,
            literal=literal,
            case_sensitive=case_sensitive,
            max_results=effective_max_results,
            **({"coverage": coverage} if coverage is not None else {}),
        )
        if thread_data is not None:
            matches = [
                GrepMatch(
                    path=mask_local_paths_in_output(match.path, thread_data),
                    line_number=match.line_number,
                    line=match.line,
                )
                for match in matches
            ]
        # The gate above only covers `path` itself; the search descends into it,
        # so a root above a disabled skill still surfaces its file contents.
        allowed = set(_drop_disabled_skill_paths([match.path for match in matches], user_id=user_id, sandbox=sandbox))
        visible = [match for match in matches if match.path in allowed]
        text = _format_grep_results(requested_path, visible, truncated)
        if coverage is None or len(visible) != len(matches):
            return text
        # The only long file may have grown past the directory size limit between calls.
        if not coverage.long_lines and not (literal and coverage.skipped_files):
            return text
        query = {"path": requested_path, "pattern": pattern, "glob": glob, "case_sensitive": case_sensitive}
        return _grep_long_line_result(runtime, text, coverage, query, literal=literal, has_matches=bool(visible), truncated=truncated)
    except SandboxCapacityExceededError as e:
        return _sandbox_capacity_result(runtime, e, "grep")
    except SandboxError as e:
        return f"Error: {e}"
    except FileNotFoundError:
        return f"Error: Directory not found: {requested_path}"
    except NotADirectoryError:
        return f"Error: Path is not a directory: {requested_path}"
    except re.error as e:
        return f"Error: Invalid regex pattern: {e}"
    except PermissionError as e:
        detail = _sanitize_error(e, runtime) if e.filename is not None else requested_path
        return f"Error: Permission denied: {detail}"
    except Exception as e:
        return f"Error: Unexpected error searching file contents: {_sanitize_error(e, runtime)}"


async def _grep_tool_async(
    runtime: Runtime,
    pattern: str,
    path: str,
    description: str = "",
    glob: str | None = None,
    literal: bool = False,
    case_sensitive: bool = False,
    max_results: int = _DEFAULT_GREP_MAX_RESULTS,
) -> str | ToolMessage:
    return await _run_sync_tool_after_async_sandbox_init(
        grep_tool.func,
        runtime,
        pattern,
        path,
        description,
        glob,
        literal,
        case_sensitive,
        max_results,
    )


grep_tool.coroutine = _grep_tool_async


def _read_file_from_sandbox(
    runtime: Runtime | None,
    path: str,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
) -> str:
    """Read through the sandbox while preserving provider-owned mount paths."""
    sandbox = ensure_sandbox_initialized(runtime)
    ensure_thread_directories_exist(runtime)
    if is_local_sandbox(runtime):
        path = _resolve_local_read_path(path, get_thread_data(runtime))
    if start_line is None and end_line is None:
        return sandbox.read_file(path)
    return sandbox.read_file(path, start_line=start_line, end_line=end_line)


def read_current_file_content(runtime: Runtime | None, path: str) -> str:
    """Read the full current content of ``path`` using read_file's resolution rules.

    Shared by ``read_file_tool`` and ``ReadBeforeWriteMiddleware`` (issue #3857)
    so the gate hashes exactly the bytes the read tool would see. Raises
    ``FileNotFoundError`` when the file does not exist; other sandbox errors
    propagate to the caller.
    """
    return _read_file_from_sandbox(runtime, path)


def _lookup_runtime_sandbox(runtime: Runtime | None) -> Sandbox | None:
    """Return the runtime's sandbox without acquiring one, or None.

    The read-before-write gate already ran a read through the sandbox, so the
    instance is registered; the lookup performs no I/O. A runtime without a
    concrete sandbox id, or an older provider without the class, yields None
    and the caller keeps the conservative prefix check.
    """
    if runtime is None or runtime.state is None:
        return None
    sandbox_state, _ = unwrap_sandbox(runtime.state.get("sandbox"))
    if not isinstance(sandbox_state, dict):
        return None
    sandbox_id = sandbox_state.get("sandbox_id")
    if not isinstance(sandbox_id, str):
        return None
    try:
        return get_sandbox_provider().get(sandbox_id)
    except Exception:
        return None


def read_result_reports_failure(runtime: Runtime | None, content: str, *, sandbox: Sandbox | None = None) -> bool:
    """Whether a ``read_file`` result reports a failed read instead of file content.

    A provider that declares ``marks_read_failures`` wraps failures in
    ``ReadFailureText``, so a genuine file whose content starts with ``Error:``
    is content. A provider that does not declare it — an out-of-tree provider
    or a test double — keeps the older conservative prefix check, so its error
    strings are still reported as failures.
    """
    if isinstance(content, ReadFailureText):
        return True
    if getattr(runtime, "state", None) is None:
        # No sandbox state to classify: keep the conservative prefix check.
        return content.startswith(_READ_ERROR_PREFIX)
    if is_local_sandbox(runtime):
        return False
    if not content.startswith(_READ_ERROR_PREFIX):
        return False
    target = sandbox if sandbox is not None else _lookup_runtime_sandbox(runtime)
    return target is None or not getattr(target, "marks_read_failures", False)


def _ranged_read_hits_a_line(runtime: Runtime | None, path: str, line: int) -> bool:
    """Whether ``line`` exists, given that a ranged read of it came back empty.

    Providers join selected lines with newlines, so reading the previous line
    together with this one yields a newline only if this line exists.
    """
    return "\n" in _read_file_from_sandbox(runtime, path, start_line=line - 1, end_line=line)


def _read_file_result(runtime: Runtime, content: str, *, status: str = "success", error_type: str | None = None) -> str | ToolMessage:
    """Stamp execution state at the producer; file text is never a status signal."""
    call_id = getattr(runtime, "tool_call_id", None)
    if not isinstance(call_id, str) or not call_id:
        # Keep direct Python callers that have no LangChain tool call compatible.
        return content
    return ToolMessage(
        content=content,
        name="read_file",
        tool_call_id=call_id,
        status="error" if status == "error" else "success",
        additional_kwargs={
            "deerflow_tool_meta": {
                "status": status,
                "error_type": error_type,
                "recoverable_by_model": True,
                "recommended_next_action": "try_alternative" if status == "error" else "continue",
                "source": "tool_return",
            }
        },
    )


def _binary_file_error(requested_path: str) -> str:
    """Actionable hint shared by read_file and str_replace for non-UTF-8 files."""
    return (
        f"Error: cannot read '{requested_path}' as text — it appears to be a binary file "
        "(e.g. .xlsx, .pdf, or an image). read_file only supports UTF-8 text. Use bash with a "
        "suitable library instead (pandas/openpyxl for spreadsheets), or view_image for images."
    )


def _read_file_failure(runtime: Runtime, content: str, exc: BaseException | None = None) -> str | ToolMessage:
    category = "unknown"
    if isinstance(exc, (FileNotFoundError, SandboxFileNotFoundError)):
        category = "not_found"
    elif isinstance(exc, (PermissionError, SandboxPermissionError, SandboxAuthorizationError)):
        category = "permission"
    elif isinstance(exc, (TimeoutError, ConnectionError)):
        category = "transient"
    return _read_file_result(runtime, content, status="error", error_type=category)


@tool("read_file", parse_docstring=True)
def read_file_tool(
    runtime: Runtime,
    path: str,
    description: str = "",
    start_line: int | None = None,
    end_line: int | None = None,
    start_column: int | None = None,
) -> str | ToolMessage:
    """Read the contents of a text file. Use this to examine source code, configuration files, logs, or any text-based file.

    Ranges returning 1-40 lines from uploads or workspace files show source line labels when the labeled output fits the budget.
    For edits or writes, copy only the text after the first ' | ' on each labeled line.

    Args:
        path: The **absolute** path to the file to read.
        description: Optional short explanation of this read shown in the UI.
        start_line: Optional starting line number (1-indexed, inclusive). Omit to start at the first line.
        end_line: Optional ending line number (1-indexed, inclusive). Omit to read through the last line.
        start_column: Optional starting Unicode code-point position (1-indexed). Requires explicit, equal start_line and end_line.
            Use the column in the truncation notice to continue a long line. Positions after 1 return text without a line label.
    """
    requested_path = path
    try:
        # Block access to disabled skill files
        if _is_disabled_skill_path(path, user_id=resolve_runtime_user_id(runtime)):
            skill_name = _extract_skill_name_from_skills_path(path) or "unknown"
            return _read_file_result(runtime, f"Error: Skill '{skill_name}' is disabled. Access to its files is blocked. Enable the skill in settings before using it.", status="error", error_type="permission")
        if start_line is not None and start_line < 1:
            return _read_file_failure(runtime, READ_FILE_INVALID_START_LINE)
        effective_start = start_line or 1
        if end_line is not None and end_line < 1:
            return _read_file_failure(runtime, READ_FILE_INVALID_END_LINE)
        if end_line is not None and effective_start > end_line:
            return _read_file_failure(runtime, READ_FILE_INVALID_RANGE)
        if start_column is not None:
            if start_column < 1:
                return _read_file_failure(runtime, "(start_column must be >= 1)")
            if start_line is None or start_line != end_line:
                return _read_file_failure(runtime, "(start_column requires explicit and equal start_line and end_line)")
        column = start_column or 1

        requested_path = path
        use_line_range = start_line is not None or end_line is not None
        if use_line_range:
            content = _read_file_from_sandbox(runtime, path, start_line=start_line, end_line=end_line)
        else:
            content = read_current_file_content(runtime, path)
        # A blank line and a line past the end both read back as "".
        if not content and start_line is not None and start_line > 1 and not _ranged_read_hits_a_line(runtime, path, start_line):
            return _read_file_failure(runtime, READ_FILE_START_LINE_EXCEEDS)
        if content and read_result_reports_failure(runtime, content):
            # The provider reported a failed read as text. Returning it as a
            # success would let the read-before-write mark be stamped from a
            # follow-up read the model never saw.
            return _read_file_failure(runtime, content)
        if column > 1:
            if column > len(content):
                return _read_file_failure(runtime, "(start_column exceeds line length)")
            content = content[column - 1 :]
        if not content:
            return _read_file_result(runtime, READ_FILE_EMPTY)
        try:
            from deerflow.config.app_config import get_app_config

            sandbox_cfg = get_app_config().sandbox
            max_chars = sandbox_cfg.read_file_output_max_chars if sandbox_cfg else 50000
        except Exception:
            max_chars = 50000
        # Line numbers in the marker are file line numbers, so a ranged read passes its offset along.
        output = _truncate_read_file_output(content, max_chars, line_offset=effective_start - 1, joined_lines=use_line_range, ends_at_eof=end_line is None, start_column=column)
        call_id = getattr(runtime, "tool_call_id", None)
        # Leave in-band provider failures and range markers recognizable to consumers.
        if (
            use_line_range
            and column == 1
            and isinstance(call_id, str)
            and call_id
            and requested_path.startswith((f"{VIRTUAL_PATH_PREFIX}/uploads/", f"{VIRTUAL_PATH_PREFIX}/workspace/"))
            and output == content
            and content.strip() not in READ_FILE_NO_CONTENT_RESULTS
        ):
            # A provider's ranged result joins source lines, including a trailing empty line.
            lines = content.split("\n")
            if 1 <= len(lines) <= READ_FILE_NUMBERED_MAX_LINES and (end_line is None or len(lines) <= end_line - effective_start + 1):
                rows = "\n".join(f"{number} | {line}" for number, line in enumerate(lines, start=effective_start))
                # Write tools accept literal 'N | ' text. A verbatim write-back of
                # this display can therefore persist the labels as file content.
                numbered = "Source lines (for exact edits, copy the text after the first ' | '):\n" + rows
                if max_chars == 0 or len(numbered) <= max_chars:
                    output = numbered
        return _read_file_result(runtime, output, status="partial_success" if max_chars != 0 and len(content) > max_chars else "success")
    except SandboxCapacityExceededError as e:
        return _sandbox_capacity_result(runtime, e, "read_file")
    except SandboxError as e:
        return _read_file_failure(runtime, f"Error: {e}", e)
    except FileNotFoundError as e:
        return _read_file_failure(runtime, f"Error: File not found: {requested_path}", e)
    except PermissionError as e:
        return _read_file_failure(runtime, f"Error: Permission denied reading file: {requested_path}", e)
    except IsADirectoryError as e:
        return _read_file_failure(runtime, f"Error: Path is a directory, not a file: {requested_path}", e)
    except UnicodeDecodeError as e:
        return _read_file_failure(runtime, _binary_file_error(requested_path), e)
    except Exception as e:
        return _read_file_failure(runtime, f"Error: Unexpected error reading file: {_sanitize_error(e, runtime)}", e)


async def _read_file_tool_async(
    runtime: Runtime,
    path: str,
    description: str = "",
    start_line: int | None = None,
    end_line: int | None = None,
    start_column: int | None = None,
) -> str | ToolMessage:
    return await _run_sync_tool_after_async_sandbox_init(read_file_tool.func, runtime, path, description, start_line, end_line, start_column, _error_result=partial(_read_file_failure, runtime))


read_file_tool.coroutine = _read_file_tool_async


#: Placeholders that stand in for a write payload in the model-bound request,
#: paired with why the harness produced that one and how the model recovers.
#: Both are framework text the model can copy back out of its own history.
_ELISION_PLACEHOLDERS: tuple[tuple[str, str], ...] = (
    (
        WRITE_ELISION_PLACEHOLDER_TEMPLATE,
        "It stands in for a write_file payload that the harness removed from the "
        "model-bound request because a later read or write superseded it; the real "
        "content is the file on disk. Call read_file on the target path and write "
        "the actual content.",
    ),
    (
        READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE,
        "It stands in for the payload of a call the read-before-write gate blocked, so nothing was written and the file is unchanged. Call read_file on the target path, then re-issue the call with the actual content.",
    ),
)


def _placeholder_pattern(template: str) -> str:
    """Return a regex matching any rendering of ``template``."""
    # Escape regex metacharacters in both Python and JSON Schema.
    pattern = re.sub(r"([\\.^$|?*+(){}\[\]])", r"\\\1", template)
    pattern = pattern.replace(r"\{chars\}", r"[0-9]+")
    return pattern.replace(r"\{tool_name\}", r"(?:write_file|str_replace)")


def elision_placeholder_error(value: str, *, argument: str = "write_file content") -> str | None:
    """Reject a complete framework placeholder, allowing surrounding whitespace.

    Two placeholders replace a blocked or superseded write payload in the
    model-bound request: the tool-output budget's ``content elided`` text
    (issues #5328, #7319) and the read-before-write gate's ``payload elided``
    text (issue #8832). The model has copied back both, and either copy turns a
    deliverable into one line of framework text, so both are refused here. A
    placeholder quoted inside a larger document is real work and stays allowed.
    """
    stripped = value.strip()
    for template, explanation in _ELISION_PLACEHOLDERS:
        if re.fullmatch(_placeholder_pattern(template), stripped) is None:
            continue
        return f"Error: {argument} is the tool-call elision placeholder, which is framework-generated history text rather than file content. Nothing was written. {explanation}"
    return None


def _effective_write_file_max_bytes() -> int:
    """Return the active size cap for non-append write_file calls.

    Reads ``DEERFLOW_WRITE_FILE_MAX_BYTES`` at call time (not import time)
    so tests and runtime tweaks take effect without restart. Falls back to
    the default on missing/malformed values. A non-positive value disables
    the guard.
    """
    raw = os.environ.get(_WRITE_FILE_MAX_BYTES_ENV)
    if raw is None:
        return _WRITE_FILE_CONTENT_MAX_BYTES
    try:
        return int(raw)
    except ValueError:
        return _WRITE_FILE_CONTENT_MAX_BYTES


@tool("write_file", parse_docstring=True)
def write_file_tool(
    runtime: Runtime,
    path: str,
    content: str,
    description: str = "",
    append: bool = False,
) -> str | ToolMessage:
    """Write text content to a file. By default this overwrites the target file; set append=True to add content to the end without replacing existing content.

    READ-BEFORE-WRITE (issue #3857): if the target file already exists (including
    append=True), you must have read its CURRENT version with read_file first.
    Any write invalidates earlier reads, so re-read between consecutive
    modifications — a ranged read of the relevant section is enough. Writes
    that fail this check are rejected with an error.

    SIZE POLICY (issue #3189):
    A single non-append write_file call must not exceed 80 KB of UTF-8 content.
    Oversized single-shot writes correlate with LLM streaming chunk-gap
    timeouts because the tool-call JSON payload — which the model must emit as
    one continuous stream — grows past the safe window. For larger documents,
    use ONE of these strategies (write_file rejects oversized payloads with an
    actionable error):

      1. INCREMENTAL EDIT (preferred for revisions): after the initial write,
         use `str_replace` to surgically update sections. This is the same
         pattern Claude Code's Write+Edit and OpenAI Codex's apply_patch use,
         and keeps each tool call's payload small.
      2. APPEND-IN-CHUNKS (for new long-form content): split the document into
         sections, each well under 80 KB. First call uses append=False to
         create the file; subsequent calls use append=True. The 80 KB cap does
         NOT apply to append=True calls.

    Operators can override the cap via env var `DEERFLOW_WRITE_FILE_MAX_BYTES`
    (0 disables the guard entirely). Raising it risks streaming timeouts.

    PLACEHOLDER GUARD (issues #7319, #8832):
    A call whose content is a framework elision placeholder is rejected. Both
    the tool-output budget middleware's ``content elided`` text and the
    read-before-write gate's ``payload elided`` text are framework-owned history
    compression, never file content: the model occasionally copies one out of
    its own history and submits it as a write, which silently replaces a real
    deliverable with a ~200-byte placeholder. Re-read the source and write the
    actual content instead.

    Args:
        path: The **absolute** path to the file to write to.
        content: The content to write to the file.
        description: Optional short explanation of this write shown in the UI.
        append: Whether to append content to the end of the file instead of overwriting it. Defaults to False.
    """
    placeholder_error = elision_placeholder_error(content)
    if placeholder_error is not None:
        return placeholder_error
    if not append:
        max_bytes = _effective_write_file_max_bytes()
        if max_bytes > 0:
            content_bytes = len(content.encode("utf-8"))
            if content_bytes > max_bytes:
                return (
                    f"Error: write_file content ({content_bytes} bytes) exceeds the "
                    f"{max_bytes}-byte single-call limit. Split the content into smaller "
                    "pieces: either (a) write the first section now, then use `str_replace` "
                    "for further edits, or (b) call write_file again with append=True "
                    "carrying the next section. See SIZE POLICY in the tool docstring "
                    "or issue #3189 for the rationale."
                )
    try:
        requested_path = path
        _reject_readonly_virtual_write_path(path)
        sandbox = ensure_sandbox_initialized(runtime)
        ensure_thread_directories_exist(runtime)
        if is_local_sandbox(runtime):
            thread_data = get_thread_data(runtime)
            validate_local_tool_path(path, thread_data)
            if not _is_custom_mount_path(path):
                path = _resolve_and_validate_user_data_path(path, thread_data)
            # Custom mount paths are resolved by LocalSandbox._resolve_path()
        with get_file_operation_lock(sandbox, path):
            sandbox.write_file(path, content, append)
        return "OK"
    except SandboxCapacityExceededError as e:
        return _sandbox_capacity_result(runtime, e, "write_file")
    except SandboxError as e:
        return _format_write_file_error(requested_path, e, runtime)
    except PermissionError:
        return _truncate_write_file_error_detail(
            f"Error: Permission denied writing to file: {requested_path}",
            _DEFAULT_WRITE_FILE_ERROR_MAX_CHARS,
        )
    except IsADirectoryError:
        return _truncate_write_file_error_detail(
            f"Error: Path is a directory, not a file: {requested_path}",
            _DEFAULT_WRITE_FILE_ERROR_MAX_CHARS,
        )
    except OSError as e:
        return _format_write_file_error(requested_path, e, runtime)
    except Exception as e:
        return _format_write_file_error(requested_path, e, runtime)


async def _write_file_tool_async(
    runtime: Runtime,
    path: str,
    content: str,
    description: str = "",
    append: bool = False,
) -> str | ToolMessage:
    placeholder_error = elision_placeholder_error(content)
    if placeholder_error is not None:
        return placeholder_error
    try:
        await run_sync_lifecycle_operation(_reject_readonly_virtual_write_path, path)
    except PermissionError:
        return _truncate_write_file_error_detail(
            f"Error: Permission denied writing to file: {path}",
            _DEFAULT_WRITE_FILE_ERROR_MAX_CHARS,
        )
    return await _run_sync_tool_after_async_sandbox_init(write_file_tool.func, runtime, path, content, description, append)


write_file_tool.coroutine = _write_file_tool_async


def _replace_keeping_line_endings(content: str, old_str: str, new_str: str, replace_all: bool) -> str | None:
    """Return ``content`` with ``old_str`` replaced, or None when it is absent.

    A file without CRLF is matched and written literally. In a file with CRLF,
    a CRLF is one line break, and a match never starts or ends between its
    ``\\r`` and ``\\n``. An ``old_str`` without ``\\r\\n``, as a ranged read
    (lines joined with ``\\n``) or the model writes it, matches with each
    ``\\n`` read as an LF or a CRLF and every other character, ``\\r``
    included, matching itself. An ``old_str`` with ``\\r\\n``, as copied from
    a full read, matches as written or with every line break spelled CRLF; a
    leading ``\\n`` may also be the LF of a CRLF.
    Matches are taken in file order without overlapping, as ``str.replace``
    takes them: the first one, or every one with ``replace_all``. The n-th line
    break of ``new_str`` is written in the ending of the n-th line break inside
    the match, and later ones in the ending of the last; a match without a line
    break lends the ending of the line it is on (on a last line without one,
    the line before). Everything outside the matches keeps its bytes.

    Every search is a fixed number of forward scans of ``content``, so the
    time is linear in the file and the snippet whatever they contain. That is why a snippet that
    itself mixes ``\\r\\n`` and ``\\n`` does not also match lines that mix their
    endings in another way: that search is a subset match, which no forward
    scan does, and checking each overlapping candidate in turn is quadratic.
    """
    if not old_str:
        # str_replace treats an empty old_str as a no-op edit.
        return content
    count = -1 if replace_all else 1
    exact = _exact_replacement(content, old_str, new_str)
    if exact is not None:
        needle, replacement = exact
        return content.replace(needle, replacement, count) if needle in content else None
    spans = _mixed_ending_spans(content, old_str)
    if not replace_all:
        spans = islice(spans, 1)
    new_lines = new_str.replace("\r\n", "\n").split("\n")
    return _splice_keeping_line_endings(content, ((start, stop, new_lines) for start, stop in spans))


def _exact_replacement(content: str, old_str: str, new_str: str) -> tuple[str, str] | None:
    """Return the literal search and replacement when per-span endings are unnecessary."""
    if "\r\n" not in content or not ("\r" in old_str or "\n" in old_str or "\n" in new_str):
        # Without CRLF in the file, or without a line break or CR on either
        # side, the rule above matches and writes exactly as str.replace.
        return old_str, new_str
    flat_old = old_str.replace("\r\n", "\n")
    if content.count("\r\n") == content.count("\n") and not flat_old.endswith("\r"):
        # Every line break is a CRLF, so the CRLF spelling of old_str finds the
        # same matches in place. Only a trailing bare "\r" could differ, by
        # matching the "\r" of a CRLF, and that case takes the general path.
        return flat_old.replace("\n", "\r\n"), new_str.replace("\r\n", "\n").replace("\n", "\r\n")
    return None


def _mixed_ending_spans(content: str, old_str: str, *, overlapping: bool = False) -> Iterator[tuple[int, int]]:
    if "\r\n" not in old_str:
        return _flat_spans(content, old_str, overlapping=overlapping)
    crlf_old = old_str.replace("\r\n", "\n").replace("\n", "\r\n")
    return _spelled_spans(content, old_str, crlf_old, overlapping=overlapping)


def _flat_spans(content: str, flat_old: str, *, overlapping: bool = False) -> Iterator[tuple[int, int]]:
    """Yield the spans of ``content`` that read as ``flat_old`` with CRLF read as LF."""
    flat = content.replace("\r\n", "\n")
    # content[:pos] reads as flat[:flat_pos]. Matches arrive in file order, so
    # each step counts only the CRLFs since the previous one: linear time and
    # no per-line bookkeeping.
    pos = flat_pos = 0
    index = flat.find(flat_old)
    while index >= 0:
        bounds = []
        for target in (index, index + len(flat_old)):
            while True:
                end = pos + target - flat_pos
                crlfs = content.count("\r\n", pos, end)
                if end > pos and content[end - 1] == "\r" and content.startswith("\n", end):
                    # A CRLF is one flat character: never stop between its \r and \n.
                    crlfs += 1
                    end += 1
                flat_pos += end - pos - crlfs
                pos = end
                if not crlfs:
                    break
            bounds.append(pos)
        yield bounds[0], bounds[1]
        if overlapping:
            # Batch uniqueness only asks for the first two matches. Resume
            # from the previous start so a match inside its span is visible.
            pos, flat_pos = bounds[0], index
        index = flat.find(flat_old, index + (1 if overlapping else len(flat_old)))


def _spelled_spans(content: str, *spellings: str, overlapping: bool = False) -> Iterator[tuple[int, int]]:
    """Yield the spans of ``content`` spelled as one of ``spellings``."""
    finders = [_crlf_safe_finder(content, spelling) for spelling in dict.fromkeys(spellings)]
    found = [find(0) for find in finders]
    while spans := [span for span in found if span is not None]:
        start, stop = min(spans)
        yield start, stop
        # Two spellings that match at the same offset match the same text:
        # elsewhere they differ where one has "\n" and the other "\r\n". A
        # finder advances past the chosen span, or past just its start for
        # batch uniqueness. A CRLF start must advance past both characters.
        next_start = stop
        if overlapping:
            next_start = start + (2 if content.startswith("\r\n", start) else 1)
        found = [span if span is None or span[0] >= next_start else find(next_start) for span, find in zip(found, finders)]


def _crlf_safe_finder(content: str, spelling: str) -> Callable[[int], tuple[int, int] | None]:
    """Return a function that finds ``spelling`` in ``content`` from an offset, never splitting a CRLF.

    Inside a match, the spelling's own characters already tell a CRLF from a
    bare ``\\r`` or LF; only its first and last character can meet half a
    CRLF of the file. A leading ``\\n`` may be the LF of a CRLF, and the match
    then starts at that CRLF's ``\\r``. A trailing ``\\r`` must not be the CR
    of a CRLF.
    """
    if spelling.endswith("\r") and spelling + "\n" in content:
        # Skipping a candidate that ends on the CR of a CRLF and searching
        # again from the next offset rescans the overlap of every skipped
        # candidate, which is quadratic. re scans a pattern whose literal
        # prefix is the whole spelling with a KMP overlap table, and checks the
        # lookahead once per candidate. Compiling costs time linear in the
        # spelling, so plain str.find serves every file where no candidate
        # can be skipped.
        regex = re.compile(re.escape(spelling) + r"(?!\n)")

        def locate(pos: int) -> int:
            match = regex.search(content, pos)
            return match.start() if match else -1

    else:

        def locate(pos: int) -> int:
            return content.find(spelling, pos)

    def find(pos: int) -> tuple[int, int] | None:
        index = locate(pos)
        if index < 0:
            return None
        start = index - 1 if spelling.startswith("\n") and index > 0 and content[index - 1] == "\r" else index
        return start, index + len(spelling)

    return find


def _splice_keeping_line_endings(content: str, spans: Iterator[tuple[int, int, list[str]]]) -> str | None:
    """Splice ordered spans with replacement lines spelled in the matched endings."""
    out = io.StringIO()
    copied = 0
    line_end = -1
    line_crlf = False
    found = False
    for start, stop, new_lines in spans:
        found = True
        endings: list[str] = []
        at = start
        while len(endings) < len(new_lines) - 1:
            at = content.find("\n", at, stop) + 1
            if not at:
                break
            endings.append("\r\n" if content[at - 2 : at] == "\r\n" else "\n")
        if not endings and len(new_lines) > 1:
            if start > line_end:
                line_end = content.find("\n", start)
                if line_end < 0:
                    line_end = len(content)
                    line_break = content.rfind("\n", 0, start)
                else:
                    line_break = line_end
                line_crlf = line_break > 0 and content[line_break - 1] == "\r"
            endings.append("\r\n" if line_crlf else "\n")
        out.write(content[copied:start])
        out.write(new_lines[0])
        for n, line in enumerate(new_lines[1:]):
            out.write(endings[min(n, len(endings) - 1)])
            out.write(line)
        copied = stop
    if not found:
        return None
    out.write(content[copied:])
    return out.getvalue()


_REPLACEMENT_TEXT_SCHEMA = {
    "not": {"anyOf": [{"pattern": rf"^\s*{_placeholder_pattern(template)}\s*$"} for template, _ in _ELISION_PLACEHOLDERS]},
}


@with_config(ConfigDict(extra="forbid"))
class _StringEdit(TypedDict):
    old_str: Annotated[str, Field(min_length=1)]
    new_str: Annotated[str, Field(json_schema_extra=_REPLACEMENT_TEXT_SCHEMA)]


def _reject_null_str_replace_arg(value: object) -> object:
    if value is None:
        raise ValueError("omit the argument instead of passing null")
    return value


_NonNullStrReplaceArg = BeforeValidator(_reject_null_str_replace_arg)


def _omitted_str_replace_arg() -> None:
    return None


# These callbacks belong to one tool call and receive the tool's locked
# snapshot. The middleware owns each policy and its structured error.
_STR_REPLACE_VERSION_CHECK: ContextVar[tuple[str | None, str, Callable[[str | OSError | UnicodeDecodeError], ToolMessage | None]] | None] = ContextVar("str_replace_version_check", default=None)
_STR_REPLACE_SYNTAX_CHECK: ContextVar[tuple[str | None, str, Callable[[str, str], ToolMessage | None]] | None] = ContextVar("str_replace_syntax_check", default=None)


def _validate_str_replace_args(old_str: str | None, new_str: str | None, replace_all: bool | None, edits: list[_StringEdit] | None) -> str | None:
    if edits is None:
        if old_str is None or new_str is None:
            return "Error: Provide both old_str and new_str, or provide edits."
        return elision_placeholder_error(new_str, argument="str_replace new_str")
    if old_str is not None or new_str is not None or replace_all is not None:
        return "Error: edits cannot be combined with old_str, new_str, or replace_all."
    if not edits:
        return "Error: edits must be a non-empty array."
    for index, edit in enumerate(edits, 1):
        if not edit["old_str"]:
            return f"Error: Edit {index} requires a non-empty old_str."
        error = elision_placeholder_error(edit["new_str"], argument=f"str_replace edit {index} new_str")
        if error is not None:
            return error
    return None


class _StrReplaceArgs(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "oneOf": [
                {"required": ["old_str", "new_str"], "not": {"required": ["edits"]}},
                {"required": ["edits"], "not": {"anyOf": [{"required": [name]} for name in ("old_str", "new_str", "replace_all")]}},
            ],
        },
    )

    path: str = Field(description="The absolute path to the file to edit.")
    old_str: Annotated[str | SkipJsonSchema[None], _NonNullStrReplaceArg] = Field(default_factory=_omitted_str_replace_arg, description="The substring to replace in a single edit.")
    new_str: Annotated[str | SkipJsonSchema[None], _NonNullStrReplaceArg] = Field(
        default_factory=_omitted_str_replace_arg, description="The replacement for a single edit. Use an empty string to delete.", json_schema_extra=_REPLACEMENT_TEXT_SCHEMA
    )
    description: str = Field(default="", description="Optional short explanation of this replacement shown in the UI.")
    replace_all: Annotated[StrictBool | SkipJsonSchema[None], _NonNullStrReplaceArg] = Field(default_factory=_omitted_str_replace_arg, description="Replace all occurrences in a single edit. If omitted or false, replace only the first.")
    edits: Annotated[Annotated[list[_StringEdit], Field(min_length=1)] | SkipJsonSchema[None], _NonNullStrReplaceArg] = Field(
        default_factory=_omitted_str_replace_arg, description="A non-empty batch of edits. Omit old_str, new_str, and replace_all at the top level."
    )

    @model_validator(mode="after")
    def _validate_edit(self) -> Self:
        if error := _validate_str_replace_args(self.old_str, self.new_str, self.replace_all, self.edits):
            raise ValueError(error)
        return self


class _StrReplaceInput(_StrReplaceArgs):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    runtime: Runtime


class _StrReplaceTool(StructuredTool):
    @property
    def tool_call_schema(self) -> type[BaseModel]:
        # LangChain's projected input model omits model-level schema and validation.
        return _StrReplaceArgs


def _batch_str_replace(content: str, edits: list[_StringEdit]) -> tuple[str | None, str | None]:
    """Locate unique anchors in the original snapshot before splicing any edit."""
    located: list[tuple[int, int, int, list[str]]] = []
    for index, edit in enumerate(edits, 1):
        old_str, new_str = edit["old_str"], edit["new_str"]
        exact = _exact_replacement(content, old_str, new_str)
        if exact is not None:
            needle, replacement = exact
            start = content.find(needle)
            span = None if start < 0 else (start, start + len(needle))
            multiple = span is not None and content.find(needle, start + 1) >= 0
            new_lines = [replacement]
        else:
            spans = _mixed_ending_spans(content, old_str, overlapping=True)
            span = next(spans, None)
            multiple = next(spans, None) is not None
            new_lines = new_str.replace("\r\n", "\n").split("\n")
        if span is None:
            reason = elision_placeholder_error(old_str, argument=f"str_replace edit {index} old_str")
            return None, reason or f"Error: Edit {index} anchor was not found in the original file."
        if multiple:
            return None, f"Error: Edit {index} anchor matches multiple locations in the original file."
        located.append((*span, index, new_lines))
    located.sort()
    for (_, stop, index, _), (start, _, other, _) in pairwise(located):
        if start < stop:
            first, second = sorted((index, other))
            return None, f"Error: Edit {first} overlaps edit {second} in the original file."
    return _splice_keeping_line_endings(content, ((start, stop, lines) for start, stop, _, lines in located)), None


def str_replace_tool(
    runtime: Runtime,
    path: str,
    old_str: str | None = None,
    new_str: str | None = None,
    description: str = "",
    replace_all: bool | None = None,
    edits: list[_StringEdit] | None = None,
) -> str | ToolMessage:
    """Replace text in one existing file. Use either old_str and new_str, or edits.

    For multiple changes to one file, prefer one batch. Each batch anchor must
    appear exactly once in the original file and must not overlap another
    anchor. All edits are validated before a single write.

    READ-BEFORE-WRITE (issue #3857): you must have read the file's CURRENT
    version with read_file first; any write invalidates earlier reads.

    PLACEHOLDER GUARD (issue #8832): A framework elision placeholder is rejected
    as any ``new_str``. It can be used as ``old_str`` to replace a copy already in the
    file. If it does not match, call read_file before retrying with the actual
    text.
    """
    error = _validate_str_replace_args(old_str, new_str, replace_all, edits)
    if error is not None:
        return error
    version_check = _STR_REPLACE_VERSION_CHECK.get()
    syntax_check = _STR_REPLACE_SYNTAX_CHECK.get()
    tool_call_id = getattr(runtime, "tool_call_id", None)
    for name, check in (("read-before-write", version_check), ("syntax", syntax_check)):
        if check is not None and (not tool_call_id or check[:2] != (tool_call_id, path)):
            logger.error("str_replace stopped because its %s check did not match the tool call", name)
            return "Error: Could not verify the str_replace guards. No changes were written."
    try:
        requested_path = path
        _reject_readonly_virtual_write_path(path)
        sandbox = ensure_sandbox_initialized(runtime)
        ensure_thread_directories_exist(runtime)
        is_local = is_local_sandbox(runtime)
        if is_local:
            thread_data = get_thread_data(runtime)
            validate_local_tool_path(path, thread_data)
            if not _is_custom_mount_path(path):
                path = _resolve_and_validate_user_data_path(path, thread_data)
            # Custom mount paths are resolved by LocalSandbox._resolve_path()
        with get_file_operation_lock(sandbox, path):
            try:
                content = sandbox.read_file(path)
            except (OSError, UnicodeDecodeError) as exc:
                if version_check is not None and (blocked := version_check[2](exc)) is not None:
                    return blocked
                raise
            if read_result_reports_failure(runtime, content, sandbox=sandbox):
                # read_file reported a failed read as text. Writing it back
                # would replace text inside the message and either create the
                # file or overwrite the file it describes. A provider that
                # does not mark its failures is judged by the older prefix
                # check, so an unmarked error string cannot be written back.
                return content
            if version_check is not None and (blocked := version_check[2](content)) is not None:
                return blocked
            if edits is not None:
                replaced, error = _batch_str_replace(content, edits)
                if error is not None:
                    return error
                assert replaced is not None
            elif not old_str:
                # A no-op edit. str.replace("", new_str) would insert new_str at
                # every character boundary, so this cannot fall through.
                return "OK"
            else:
                assert new_str is not None
                replaced = _replace_keeping_line_endings(content, old_str, new_str, bool(replace_all))
                if replaced is None:
                    placeholder_error = elision_placeholder_error(old_str, argument="str_replace old_str")
                    if placeholder_error is not None:
                        return placeholder_error
                    return f"Error: String to replace not found in file: {requested_path}"
            if syntax_check is not None and (blocked := syntax_check[2](content, replaced)) is not None:
                return blocked
            sandbox.write_file(path, replaced)
        return "OK"
    except SandboxCapacityExceededError as e:
        return _sandbox_capacity_result(runtime, e, "str_replace")
    except SandboxError as e:
        return f"Error: {e}"
    except FileNotFoundError:
        return f"Error: File not found: {requested_path}"
    except PermissionError:
        return f"Error: Permission denied accessing file: {requested_path}"
    except UnicodeDecodeError:
        # The read-before-write gate could not obtain text; writing anything
        # would overwrite the original bytes with mojibake.
        return _binary_file_error(requested_path)
    except Exception as e:
        return f"Error: Unexpected error replacing string: {_sanitize_error(e, runtime)}"


async def _str_replace_tool_async(
    runtime: Runtime,
    path: str,
    old_str: str | None = None,
    new_str: str | None = None,
    description: str = "",
    replace_all: bool | None = None,
    edits: list[_StringEdit] | None = None,
) -> str | ToolMessage:
    error = _validate_str_replace_args(old_str, new_str, replace_all, edits)
    if error is not None:
        return error
    try:
        await run_sync_lifecycle_operation(_reject_readonly_virtual_write_path, path)
    except PermissionError:
        return f"Error: Permission denied accessing file: {path}"
    return await _run_sync_tool_after_async_sandbox_init(
        str_replace_tool.func,
        runtime,
        path,
        old_str,
        new_str,
        description,
        replace_all,
        edits,
    )


def _str_replace_validation_message(error: ValidationError) -> str:
    # Preserve the tool's recovery hint for validation involving multiple fields.
    detail = error.errors(include_url=False, include_context=False, include_input=False)[0]
    message = detail["msg"].removeprefix("Value error, ")
    if message.startswith("Error:"):
        return message
    field = ".".join(map(str, detail["loc"])) or "str_replace arguments"
    return f"Error: Invalid {field}: {message}"


str_replace_tool = _StrReplaceTool.from_function(
    str_replace_tool,
    coroutine=_str_replace_tool_async,
    name="str_replace",
    args_schema=_StrReplaceInput,
    handle_validation_error=_str_replace_validation_message,
)
