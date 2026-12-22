import hashlib
import json
import logging
import os
import re
import shutil
import stat
from base64 import b32encode
from pathlib import Path, PureWindowsPath

from deerflow.config.runtime_paths import runtime_home
from deerflow.utils.host_paths import extended_length_path
from deerflow.utils.thread_id import validate_thread_id

# Virtual path prefix seen by agents inside the sandbox
VIRTUAL_PATH_PREFIX = "/mnt/user-data"


def collapse_sandbox_path_segments(path: str, *, treat_backslash_as_sep: bool | None = None) -> str:
    """Collapse redundant separators and ``.`` segments without resolving ``..``.

    Keeps ``..`` segments intact so mount-resolution and validation gates still
    see and reject traversal attempts instead of lexically collapsing them into
    another mount.

    By default, ``\\`` is treated as a separator only on Windows
    (``os.name == "nt"``). On POSIX, backslashes are valid literal filename
    characters and are preserved in path segments.
    """
    if treat_backslash_as_sep is None:
        treat_backslash_as_sep = os.name == "nt"
    replaced = path.replace("\\", "/") if treat_backslash_as_sep else path
    if not replaced:
        return replaced
    is_absolute = replaced.startswith("/")
    parts = [part for part in replaced.split("/") if part and part != "."]
    if is_absolute:
        return "/" + "/".join(parts)
    return "/".join(parts) if parts else "."


_SAFE_USER_ID_RE = re.compile(r"^[A-Za-z0-9_\-]+$")
_SAFE_INTEGRATION_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")
_UNSAFE_USER_ID_CHAR_RE = re.compile(r"[^A-Za-z0-9_\-]")
_SAFE_USER_ID_DIGEST_HEX_LEN = 16

logger = logging.getLogger(__name__)


class SkillSandboxScope(str):
    """Provider identity for a separate skill view over the same thread data."""

    __slots__ = ("_data_thread_id",)

    def __new__(cls, thread_id: str, allowed_skills: set[str]):
        validate_thread_id(thread_id)
        payload = json.dumps([thread_id, sorted(allowed_skills)], separators=(",", ":")).encode()
        # The dot reserves a namespace outside public thread IDs. Keep the
        # full digest in a form that also fits provider metadata labels.
        digest = b32encode(hashlib.sha256(payload).digest()).decode("ascii").rstrip("=").lower()
        scope = super().__new__(cls, "skill." + digest)
        scope._data_thread_id = thread_id
        return scope

    @property
    def data_thread_id(self) -> str:
        return self._data_thread_id

    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self


def sandbox_data_thread_id(thread_id: str) -> str:
    """Resolve a provider scope to the thread that owns its shared data."""
    return thread_id.data_thread_id if isinstance(thread_id, SkillSandboxScope) else thread_id


def _default_local_base_dir() -> Path:
    """Return the caller project's writable DeerFlow state directory."""
    return runtime_home()


def _validate_thread_id(thread_id: str) -> str:
    """Validate a thread ID before using it in filesystem paths."""
    return validate_thread_id(thread_id)


def thread_directory_name(thread_id: str) -> str:
    """Keep lowercase IDs in place and encode case-sensitive IDs using a reserved prefix."""
    validate_thread_id(thread_id)
    return thread_id if thread_id == thread_id.lower() else "~" + thread_id.encode("ascii").hex()


def thread_id_from_directory(name: str) -> str:
    """Read an encoded directory name or the original spelling from a legacy directory."""
    if not name.startswith("~"):
        return validate_thread_id(name)
    thread_id = bytes.fromhex(name[1:]).decode("ascii")
    if thread_directory_name(thread_id) != name:
        raise ValueError(f"Noncanonical thread directory: {name!r}")
    return thread_id


def current_thread_file_path(stored_path: str, relative_path: str) -> str:
    """Translate an old user-scoped host path before the filesystem can fold its case."""
    parts = Path(stored_path).parts
    suffix = ("user-data", *Path(relative_path).parts)
    prefix = parts[: -len(suffix)]
    if len(prefix) < 4 or prefix[-4] != "users" or prefix[-2] != "threads" or parts[-len(suffix) :] != suffix:
        return stored_path
    name = prefix[-1]
    if name == name.lower():
        return stored_path
    try:
        directory = thread_directory_name(name)
    except ValueError:
        # Only server-managed thread IDs participated in the directory upgrade.
        return stored_path
    return str(Path(*prefix[:-1], directory, *suffix))


def _clear_read_only_tree(root: Path) -> None:
    """Clear the read-only attribute under *root* before repeating a failed deletion.

    Windows refuses ``unlink``/``rmdir`` on a read-only file or directory, where
    POSIX needs only a writable parent, so a restored archive or a mode-preserving
    sync leaves a thread undeletable (``WinError 5``). Best effort: entries that
    vanished or cannot be stat-ed are skipped, and the retry reports what is left.
    Symlinks are skipped because ``chmod`` would follow them to their target.
    """
    for entry in (root, *root.rglob("*")):
        try:
            mode = entry.lstat().st_mode
            if stat.S_ISLNK(mode) or mode & stat.S_IWRITE:
                continue
            entry.chmod(mode | stat.S_IWRITE)
        except OSError:
            continue


def _validate_user_id(user_id: str) -> str:
    """Validate a user ID before using it in filesystem paths."""
    if not _SAFE_USER_ID_RE.fullmatch(user_id):
        raise ValueError(f"Invalid user_id {user_id!r}: only alphanumeric characters, hyphens, and underscores are allowed.")
    return user_id


def _validate_integration_id(integration_id: str) -> str:
    """Validate an integration ID before using it in filesystem paths."""
    if not _SAFE_INTEGRATION_ID_RE.fullmatch(integration_id):
        raise ValueError(f"Invalid integration_id {integration_id!r}: only alphanumeric characters, dots, hyphens, and underscores are allowed.")
    # The charset allows dots for names like ``some.integration``; reject the
    # bare ``.``/``..`` path components so a future caller cannot escape the
    # per-integration namespace via ``_join_host_path(..., integration_id, ...)``.
    if integration_id in {".", ".."}:
        raise ValueError(f"Invalid integration_id {integration_id!r}: '.' and '..' are not allowed.")
    return integration_id


def _validate_project_id(project_id: str) -> str:
    """Validate a project ID before using it in filesystem paths."""
    if not _SAFE_USER_ID_RE.fullmatch(project_id):
        raise ValueError(f"Invalid project_id {project_id!r}: only alphanumeric characters, hyphens, and underscores are allowed.")
    return project_id


def make_safe_user_id(raw: str) -> str:
    """Normalize an external identity into the user-id charset (``[A-Za-z0-9_-]``).

    IM channel ids (Feishu/Slack/Telegram) may contain characters that
    :func:`_validate_user_id` rejects. Already-safe ids pass through unchanged;
    lossy ones get a short digest suffix so two distinct inputs never share a
    storage bucket.
    """
    if not raw:
        raise ValueError("user_id must be a non-empty string.")
    sanitized = _UNSAFE_USER_ID_CHAR_RE.sub("-", raw)
    if sanitized == raw:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:_SAFE_USER_ID_DIGEST_HEX_LEN]
    return f"{sanitized}-{digest}"


def _legacy_safe_user_id(raw: str, sanitized: str) -> str:
    """Bucket name produced by the previous (SHA-1) digest revision for ``raw``."""
    digest = hashlib.sha1(raw.encode("utf-8"), usedforsecurity=False).hexdigest()[:_SAFE_USER_ID_DIGEST_HEX_LEN]
    return f"{sanitized}-{digest}"


def _join_host_path(base: str, *parts: str) -> str:
    """Join host filesystem path segments while preserving native style.

    Docker Desktop on Windows expects bind mount sources to stay in Windows
    path form (for example ``C:\\repo\\backend\\.deer-flow``).  Using
    ``Path(base) / ...`` on a POSIX host can accidentally rewrite those paths
    with mixed separators, so this helper preserves the original style.
    """
    if not parts:
        return base

    if re.match(r"^[A-Za-z]:[\\/]", base) or base.startswith("\\\\") or "\\" in base:
        result = PureWindowsPath(base)
        for part in parts:
            result /= part
        return str(result)

    result = Path(base)
    for part in parts:
        result /= part
    return str(result)


def join_host_path(base: str, *parts: str) -> str:
    """Join host filesystem path segments while preserving native style."""
    return _join_host_path(base, *parts)


class Paths:
    """
    Centralized path configuration for DeerFlow application data.

    Directory layout (host side):
        {base_dir}/
        ├── memory.json
        ├── agents/                 <-- legacy shared layout (read-only fallback)
        │   └── {agent_name}/
        │       ├── config.yaml
        │       ├── SOUL.md  <-- agent personality/identity (injected alongside lead prompt)
        │       └── memory.json
        ├── users/{user_id}/
        │   ├── USER.md       <-- per-user profile (storage/retrieval via the user-profile routes)
        │   ├── agents/...    <-- per-user custom agents (current layout)
        │   ├── skills/...    <-- per-user custom skills
        │   └── threads/
        │       └── {thread_directory_name}/
        │           └── user-data/  <-- mounted as /mnt/user-data/ inside sandbox
        │               ├── workspace/     <-- /mnt/user-data/workspace/
        │               ├── uploads/       <-- /mnt/user-data/uploads/
        │               └── outputs/       <-- /mnt/user-data/outputs/

    BaseDir resolution (in priority order):
        1. Constructor argument `base_dir`
        2. DEER_FLOW_HOME environment variable
        3. Caller project fallback: `{project_root}/.deer-flow`
    """

    def __init__(self, base_dir: str | Path | None = None) -> None:
        self._base_dir = Path(base_dir).resolve() if base_dir is not None else None

    @property
    def host_base_dir(self) -> Path:
        """Host-visible base dir for Docker volume mount sources.

        When running inside Docker with a mounted Docker socket (DooD), the Docker
        daemon runs on the host and resolves mount paths against the host filesystem.
        Set DEER_FLOW_HOST_BASE_DIR to the host-side path that corresponds to this
        container's base_dir so that sandbox container volume mounts work correctly.

        Falls back to base_dir when the env var is not set (native/local execution).
        """
        if env := os.getenv("DEER_FLOW_HOST_BASE_DIR"):
            return Path(env)
        return self.base_dir

    def _host_base_dir_str(self) -> str:
        """Return the host base dir as a raw string for bind mounts."""
        if env := os.getenv("DEER_FLOW_HOST_BASE_DIR"):
            return env
        return str(self.base_dir)

    @property
    def base_dir(self) -> Path:
        """Root directory for all application data."""
        if self._base_dir is not None:
            return self._base_dir

        if env_home := os.getenv("DEER_FLOW_HOME"):
            return Path(env_home).resolve()

        return _default_local_base_dir()

    @property
    def memory_file(self) -> Path:
        """Path to the persisted memory file: `{base_dir}/memory.json`."""
        return self.base_dir / "memory.json"

    def user_md_file(self, user_id: str) -> Path:
        """Path to a user-scoped profile file: `{base_dir}/users/{user_id}/USER.md`.

        The profile is per-user (like custom skills/agents) so one user's
        prompt context can never be written or injected for another user.
        """
        return self.user_dir(user_id) / "USER.md"

    @property
    def agents_dir(self) -> Path:
        """Legacy root for shared (pre user-isolation) custom agents: `{base_dir}/agents/`.

        New code should use :meth:`user_agents_dir` instead. This property remains
        only as a read-side fallback for installations that have not yet run the
        ``migrate_user_isolation.py`` script.
        """
        return self.base_dir / "agents"

    @property
    def managed_subagents_dir(self) -> Path:
        """Deployment-level managed subagent definitions.

        Each definition is stored as its own JSON file so an atomic replace
        never targets a mounted directory or a single shared manifest file.
        """
        return self.base_dir / "managed-subagents"

    def managed_subagent_file(self, name: str) -> Path:
        """Path to one managed subagent definition."""
        return self.managed_subagents_dir / f"{name.lower()}.json"

    def agent_dir(self, name: str) -> Path:
        """Legacy per-agent directory (no user isolation): `{base_dir}/agents/{name}/`."""
        return self.agents_dir / name.lower()

    def agent_memory_file(self, name: str) -> Path:
        """Legacy per-agent memory file: `{base_dir}/agents/{name}/memory.json`."""
        return self.agent_dir(name) / "memory.json"

    def user_dir(self, user_id: str) -> Path:
        """Directory for a specific user: `{base_dir}/users/{user_id}/`."""
        return self.base_dir / "users" / _validate_user_id(user_id)

    def prepare_user_dir_for_raw_id(self, raw_user_id: str) -> str:
        """Return the safe user ID and migrate this ID's legacy unsafe-id bucket.

        A previous branch revision used SHA-1 for unsafe external user IDs.
        New IDs use SHA-256; the legacy bucket name is recomputed from the same
        raw ID, so only this user's own old bucket can ever be moved — a
        different raw ID sharing the sanitized prefix produces a different
        legacy digest and is never touched.
        """
        safe_user_id = make_safe_user_id(raw_user_id)
        sanitized = _UNSAFE_USER_ID_CHAR_RE.sub("-", raw_user_id)
        if safe_user_id == raw_user_id:
            return safe_user_id

        users_dir = self.base_dir / "users"
        target_dir = users_dir / safe_user_id
        legacy_dir = users_dir / _legacy_safe_user_id(raw_user_id, sanitized)
        try:
            if target_dir.exists() or not legacy_dir.is_dir():
                return safe_user_id
            legacy_dir.rename(target_dir)
            logger.info("Migrated legacy unsafe-id user directory to the current digest format")
        except OSError:
            logger.exception("Failed to migrate legacy unsafe-id user directory")
        return safe_user_id

    def user_memory_file(self, user_id: str) -> Path:
        """Per-user memory file: `{base_dir}/users/{user_id}/memory.json`."""
        return self.user_dir(user_id) / "memory.json"

    def user_agents_dir(self, user_id: str) -> Path:
        """Per-user root for that user's custom agents: `{base_dir}/users/{user_id}/agents/`."""
        return self.user_dir(user_id) / "agents"

    def user_agent_dir(self, user_id: str, agent_name: str) -> Path:
        """Per-user per-agent directory: `{base_dir}/users/{user_id}/agents/{name}/`."""
        return self.user_agents_dir(user_id) / agent_name.lower()

    def user_agent_memory_file(self, user_id: str, agent_name: str) -> Path:
        """Per-user per-agent memory: `{base_dir}/users/{user_id}/agents/{name}/memory.json`."""
        return self.user_agent_dir(user_id, agent_name) / "memory.json"

    def user_skills_dir(self, user_id: str) -> Path:
        """Per-user root for that user's custom skills: `{base_dir}/users/{user_id}/skills/`."""
        return self.user_dir(user_id) / "skills"

    def user_custom_skills_dir(self, user_id: str) -> Path:
        """Per-user custom skills directory: `{base_dir}/users/{user_id}/skills/custom/`.

        This is the user-scoped replacement for the global ``{base_dir}/skills/custom/``
        directory. Custom skills are written here; public skills remain under the
        global ``{base_dir}/skills/public/`` (read-only).
        """
        return self.user_skills_dir(user_id) / "custom"

    def integration_skills_dir(self) -> Path:
        """Globally installed managed integration skills.

        Layout: ``{base_dir}/integrations/skills/{provider}/{skill}/``. The
        package contents are shared and read-only; credentials and enabled
        state remain user-scoped elsewhere under ``users/{user_id}``.
        """
        return self.base_dir / "integrations" / "skills"

    @property
    def skills_view_dir(self) -> Path:
        """Global sandbox-visible skills projection: ``{base_dir}/skills_view/``."""
        return self.base_dir / "skills_view"

    @property
    def public_skills_view_dir(self) -> Path:
        """Enabled public skills exposed to sandboxes."""
        return self.skills_view_dir / "public"

    def user_skills_view_dir(self, user_id: str) -> Path:
        """Per-user sandbox-visible skills projection root."""
        return self.user_dir(user_id) / "skills_view"

    def user_custom_skills_view_dir(self, user_id: str) -> Path:
        """Enabled custom skills exposed to one user's sandboxes."""
        return self.user_skills_view_dir(user_id) / "custom"

    def user_legacy_skills_view_dir(self, user_id: str) -> Path:
        """Enabled legacy skills exposed to one user's sandboxes."""
        return self.user_skills_view_dir(user_id) / "legacy"

    def user_integration_skills_view_dir(self, user_id: str) -> Path:
        """Enabled managed integration skills exposed to one user's sandboxes."""
        return self.user_skills_view_dir(user_id) / "integrations"

    def thread_skills_view_dir(self, thread_id: str, *, user_id: str) -> Path:
        """Sandbox-visible skill projection scoped to one user/thread.

        The directory lives below the thread root so ordinary thread deletion
        also removes its policy projection.
        """
        root = self.thread_dir(sandbox_data_thread_id(thread_id), user_id=user_id)
        if isinstance(thread_id, SkillSandboxScope):
            return root / "subagent_skills_views" / thread_id
        return root / "skills_view"

    def host_thread_skills_view_dir(self, thread_id: str, *, user_id: str) -> str:
        """Host path for a thread-scoped skill projection."""
        root = self.host_thread_dir(sandbox_data_thread_id(thread_id), user_id=user_id)
        if isinstance(thread_id, SkillSandboxScope):
            return _join_host_path(root, "subagent_skills_views", thread_id)
        return _join_host_path(root, "skills_view")

    def thread_dir(self, thread_id: str, *, user_id: str | None = None) -> Path:
        """
        Host path for a thread's data.

        When *user_id* is provided:
            `{base_dir}/users/{user_id}/threads/{thread_directory_name}/`
        Otherwise (legacy layout):
            `{base_dir}/threads/{thread_id}/`

        This directory contains a `user-data/` subdirectory that is mounted
        as `/mnt/user-data/` inside the sandbox.

        Raises:
            ValueError: If `thread_id` or `user_id` contains unsafe characters (path
                        separators or `..`) that could cause directory traversal.
        """
        if user_id is not None:
            return self.user_dir(user_id) / "threads" / thread_directory_name(thread_id)
        return self.base_dir / "threads" / _validate_thread_id(thread_id)

    def sandbox_work_dir(self, thread_id: str, *, user_id: str | None = None) -> Path:
        """
        Host path for the agent's workspace directory.
        Host: `{base_dir}/threads/{thread_id}/user-data/workspace/`
        Sandbox: `/mnt/user-data/workspace/`
        """
        return self.sandbox_user_data_dir(thread_id, user_id=user_id) / "workspace"

    def sandbox_uploads_dir(self, thread_id: str, *, user_id: str | None = None) -> Path:
        """
        Host path for user-uploaded files.
        Host: `{base_dir}/threads/{thread_id}/user-data/uploads/`
        Sandbox: `/mnt/user-data/uploads/`
        """
        return self.sandbox_user_data_dir(thread_id, user_id=user_id) / "uploads"

    def sandbox_outputs_dir(self, thread_id: str, *, user_id: str | None = None) -> Path:
        """
        Host path for agent-generated artifacts.
        Host: `{base_dir}/threads/{thread_id}/user-data/outputs/`
        Sandbox: `/mnt/user-data/outputs/`
        """
        return self.sandbox_user_data_dir(thread_id, user_id=user_id) / "outputs"

    def user_projects_dir(self, user_id: str) -> Path:
        """Host path root for one user's project shelves: ``users/{user_id}/projects/``."""
        return extended_length_path(self.user_dir(user_id) / "projects")

    def user_project_dir(self, user_id: str, project_id: str) -> Path:
        """Host path for one project: ``users/{user_id}/projects/{project_id}/``."""
        return self.user_projects_dir(user_id) / _validate_project_id(project_id)

    def project_documents_dir(self, user_id: str, project_id: str) -> Path:
        """Host path for a project's document shelf.

        Layout (Phase-2 spec §6.2): ``.staging/{uuid}`` for in-flight bytes,
        then one exclusive namespace per row at
        ``{sha256[:2]}/{sha256}/{document_id}/original/{name}`` with an
        optional ``derived/converted.md`` companion.
        """
        return self.user_project_dir(user_id, project_id) / "documents"

    def project_document_path(self, user_id: str, relpath: str) -> Path:
        """Resolve a shelf ``stored_relpath`` to its absolute host path.

        ``stored_relpath`` is stored relative to ``users/{user_id}/projects/``
        (it begins with ``{project_id}/documents/``) so a restore can re-point
        a row without moving bytes. Resolution mirrors
        :meth:`resolve_virtual_path`: join under the user projects root,
        resolve, then re-check confinement — a relpath that escapes the root
        is rejected. Relpaths only ever come from server-generated content
        addresses, never from request text (§12).
        """
        base = self.user_projects_dir(user_id).resolve()
        actual = (base / relpath).resolve()
        try:
            actual.relative_to(base)
        except ValueError:
            raise ValueError("Access denied: path traversal detected") from None
        return actual

    def acp_workspace_dir(self, thread_id: str, *, user_id: str | None = None) -> Path:
        """
        Host path for the ACP workspace of a specific thread.
        Host: `{base_dir}/threads/{thread_id}/acp-workspace/`
        Sandbox: `/mnt/acp-workspace/`

        Each thread gets its own isolated ACP workspace so that concurrent
        sessions cannot read each other's ACP agent outputs.
        """
        return self.thread_dir(sandbox_data_thread_id(thread_id), user_id=user_id) / "acp-workspace"

    def sandbox_user_data_dir(self, thread_id: str, *, user_id: str | None = None) -> Path:
        """
        Host path for the user-data root.
        Host: `{base_dir}/threads/{thread_id}/user-data/`
        Sandbox: `/mnt/user-data/`
        """
        return self.thread_dir(sandbox_data_thread_id(thread_id), user_id=user_id) / "user-data"

    def host_thread_dir(self, thread_id: str, *, user_id: str | None = None) -> str:
        """Host path for a thread directory, preserving Windows path syntax."""
        if user_id is not None:
            return _join_host_path(self._host_base_dir_str(), "users", _validate_user_id(user_id), "threads", thread_directory_name(thread_id))
        return _join_host_path(self._host_base_dir_str(), "threads", _validate_thread_id(thread_id))

    def host_sandbox_user_data_dir(self, thread_id: str, *, user_id: str | None = None) -> str:
        """Host path for a thread's user-data root."""
        return _join_host_path(self.host_thread_dir(sandbox_data_thread_id(thread_id), user_id=user_id), "user-data")

    def host_sandbox_work_dir(self, thread_id: str, *, user_id: str | None = None) -> str:
        """Host path for the workspace mount source."""
        return _join_host_path(self.host_sandbox_user_data_dir(thread_id, user_id=user_id), "workspace")

    def host_sandbox_uploads_dir(self, thread_id: str, *, user_id: str | None = None) -> str:
        """Host path for the uploads mount source."""
        return _join_host_path(self.host_sandbox_user_data_dir(thread_id, user_id=user_id), "uploads")

    def host_sandbox_outputs_dir(self, thread_id: str, *, user_id: str | None = None) -> str:
        """Host path for the outputs mount source."""
        return _join_host_path(self.host_sandbox_user_data_dir(thread_id, user_id=user_id), "outputs")

    def host_acp_workspace_dir(self, thread_id: str, *, user_id: str | None = None) -> str:
        """Host path for the ACP workspace mount source."""
        return _join_host_path(self.host_thread_dir(sandbox_data_thread_id(thread_id), user_id=user_id), "acp-workspace")

    def host_user_custom_skills_dir(self, user_id: str) -> str:
        """Host path for a user's custom skills directory, preserving Windows path syntax."""
        return _join_host_path(self._host_base_dir_str(), "users", _validate_user_id(user_id), "skills", "custom")

    def host_integration_skills_dir(self) -> str:
        """Host path for globally installed managed integration skills."""
        return _join_host_path(self._host_base_dir_str(), "integrations", "skills")

    def host_user_integration_config_dir(self, user_id: str, integration_id: str) -> str:
        """Host path for a user's managed integration runtime config directory."""
        return _join_host_path(self._host_base_dir_str(), "users", _validate_user_id(user_id), "integrations", _validate_integration_id(integration_id), "config")

    def host_user_integration_data_dir(self, user_id: str, integration_id: str) -> str:
        """Host path for a user's managed integration runtime data directory."""
        return _join_host_path(self._host_base_dir_str(), "users", _validate_user_id(user_id), "integrations", _validate_integration_id(integration_id), "data")

    def ensure_thread_dirs(self, thread_id: str, *, user_id: str | None = None) -> None:
        """Create all standard sandbox directories for a thread.

        Directories are created with mode 0o777 so that sandbox containers
        (which may run as a different UID than the host backend process) can
        write to the volume-mounted paths without "Permission denied" errors.
        The explicit chmod() call is necessary because Path.mkdir(mode=...) is
        subject to the process umask and may not yield the intended permissions.

        Includes the ACP workspace directory so it can be volume-mounted into
        the sandbox container at ``/mnt/acp-workspace`` even before the first
        ACP agent invocation.
        """
        for d in [
            self.sandbox_work_dir(thread_id, user_id=user_id),
            self.sandbox_uploads_dir(thread_id, user_id=user_id),
            self.sandbox_outputs_dir(thread_id, user_id=user_id),
            self.acp_workspace_dir(thread_id, user_id=user_id),
        ]:
            d.mkdir(parents=True, exist_ok=True)
            d.chmod(0o777)

    def delete_thread_dir(self, thread_id: str, *, user_id: str | None = None) -> None:
        """Delete all persisted data for a thread.

        Idempotent: missing thread directories are ignored. The tree is removed
        through the Windows extended-length namespace so a nested file whose full
        path exceeds ``MAX_PATH`` (for example a plugin's ``files/<sha256>.docx``
        under a deep user/thread workspace) is still unlinked. Without the prefix
        ``shutil.rmtree`` leaves the long child behind and ``os.rmdir`` fails with
        ``WinError 145``.

        A file the host marks read-only is retried once after clearing that bit,
        because Windows refuses to unlink it where POSIX only needs a writable
        parent; a file that stays undeletable still raises.
        """
        thread_dir = extended_length_path(self.thread_dir(thread_id, user_id=user_id))
        try:
            shutil.rmtree(thread_dir)
        except FileNotFoundError:
            return
        except PermissionError:
            _clear_read_only_tree(thread_dir)
            try:
                shutil.rmtree(thread_dir)
            except FileNotFoundError:
                return

    def resolve_virtual_path(self, thread_id: str, virtual_path: str, *, user_id: str | None = None) -> Path:
        """Resolve a sandbox virtual path to the actual host filesystem path.

        Args:
            thread_id: The thread ID.
            virtual_path: Virtual path as seen inside the sandbox, e.g.
                          ``/mnt/user-data/outputs/report.pdf``.
                          Leading slashes are stripped before matching.
            user_id: Optional user ID for user-scoped path resolution.

        Returns:
            The resolved absolute host filesystem path.

        Raises:
            ValueError: If the path does not start with the expected virtual
                        prefix or a path-traversal attempt is detected.
        """
        stripped = virtual_path.lstrip("/")
        prefix = VIRTUAL_PATH_PREFIX.lstrip("/")

        # Require an exact segment-boundary match to avoid prefix confusion
        # (e.g. reject paths like "mnt/user-dataX/...").
        if stripped != prefix and not stripped.startswith(prefix + "/"):
            raise ValueError(f"Path must start with /{prefix}")

        relative = stripped[len(prefix) :].lstrip("/")
        base = self.sandbox_user_data_dir(thread_id, user_id=user_id).resolve()
        actual = (base / relative).resolve()

        try:
            actual.relative_to(base)
        except ValueError:
            raise ValueError("Access denied: path traversal detected")

        return actual


# ── Singleton ────────────────────────────────────────────────────────────

_paths: Paths | None = None


def get_paths() -> Paths:
    """Return the global Paths singleton (lazy-initialized)."""
    global _paths
    if _paths is None:
        _paths = Paths()
    return _paths


def resolve_path(path: str) -> Path:
    """Resolve *path* to an absolute ``Path``.

    Relative paths are resolved relative to the application base directory.
    Absolute paths are returned as-is (after normalisation).
    """
    p = Path(path)
    if not p.is_absolute():
        p = get_paths().base_dir / path
    return p.resolve()
