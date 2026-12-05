"""Materialize enabled-only skill trees for sandbox filesystem exposure."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from deerflow.skills.parser import parse_skill_file
from deerflow.skills.types import SKILL_MD_FILE, Skill, SkillCategory
from deerflow.utils.atomic_write import cleanup_failed_atomic_write
from deerflow.utils.file_lock import retry_until_locked
from deerflow.utils.host_paths import extended_length_path

if TYPE_CHECKING:
    from deerflow.skills.storage.skill_storage import SkillStorage

logger = logging.getLogger(__name__)

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
    import msvcrt


@dataclass(slots=True)
class _ProcessLockEntry:
    lock: threading.RLock
    refcount: int = 0


_locks_guard = threading.Lock()
_process_locks: dict[Path, _ProcessLockEntry] = {}
_held_projection_locks = threading.local()
_MANIFEST_VERSION = 1
_MAX_REBUILD_ATTEMPTS = 2
_THREAD_PROJECTION_POLICY_VERSION = 2


@dataclass(frozen=True)
class SkillProjectionPaths:
    """Stable category roots mounted or uploaded by sandbox providers."""

    public: Path
    custom: Path
    legacy: Path
    integrations: Path


def get_skill_projection_paths(storage: SkillStorage) -> SkillProjectionPaths:
    from deerflow.config.paths import get_paths

    paths = getattr(storage, "_paths", None) or get_paths()
    user_id = getattr(storage, "user_id", None)
    if user_id is None:
        return SkillProjectionPaths(
            public=paths.public_skills_view_dir,
            custom=paths.skills_view_dir / "custom",
            legacy=paths.skills_view_dir / "legacy",
            integrations=paths.skills_view_dir / "integrations",
        )
    return SkillProjectionPaths(
        public=paths.public_skills_view_dir,
        custom=paths.user_custom_skills_view_dir(user_id),
        legacy=paths.user_legacy_skills_view_dir(user_id),
        integrations=paths.user_integration_skills_view_dir(user_id),
    )


def get_thread_skill_projection_paths(storage: SkillStorage, thread_id: str, *, projection_user_id: str | None = None) -> SkillProjectionPaths:
    """Return stable category roots for one user's thread policy view."""
    from deerflow.config.paths import get_paths

    if projection_user_id is None:
        projection_user_id = getattr(storage, "user_id", None)
        if projection_user_id is None:
            raise ValueError("Thread skill projections require user-scoped skill storage")
        paths = getattr(storage, "_paths", None) or get_paths()
    else:
        # Providers find a request projection at the run user's thread path.
        paths = get_paths()
    root = paths.thread_skills_view_dir(thread_id, user_id=projection_user_id)
    return SkillProjectionPaths(
        public=root / SkillCategory.PUBLIC.value,
        custom=root / SkillCategory.CUSTOM.value,
        legacy=root / SkillCategory.LEGACY.value,
        integrations=root / SkillCategory.INTEGRATION.value,
    )


def thread_skill_projection_exists(storage: SkillStorage, thread_id: str) -> bool:
    """Whether this thread has crossed into a stable policy-scoped view."""
    paths = get_thread_skill_projection_paths(storage, thread_id)
    return paths.public.parent.exists()


def projected_skill_names(paths: SkillProjectionPaths) -> tuple[str, ...]:
    """Names of the skills a sandbox actually sees in this projection."""
    from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

    view_storage = LocalSkillStorage(host_path=str(paths.public.parent))
    names: set[str] = set()
    for category, category_root, skill_file in view_storage._iter_skill_files():
        parsed = parse_skill_file(skill_file, category=category, relative_path=skill_file.parent.relative_to(category_root))
        if parsed is not None:
            names.add(parsed.name)
    return tuple(sorted(names))


def thread_skill_view_signature(paths: SkillProjectionPaths) -> str:
    """Identity of the projected bytes and layout, stable across processes."""
    return _thread_view_signature(paths)


def recorded_thread_skill_view_signature(paths: SkillProjectionPaths) -> str | None:
    """The identity this view was published with, or ``None`` when unrecorded.

    Reading the manifest keeps a run cheap; callers that must trust the view
    later compare this value with a freshly computed signature.
    """
    manifest = _read_manifest(paths.public.parent)
    if manifest is None or manifest.get("version") != _MANIFEST_VERSION:
        return None
    signature = manifest.get("view_signature")
    return signature if isinstance(signature, str) and signature else None


def shared_thread_skill_view(
    storage: SkillStorage,
    thread_id: str,
    *,
    projection_user_id: str | None = None,
) -> tuple[tuple[str, ...], str] | None:
    """Read one thread's current shared skill view without rebuilding it.

    Returns the projected skill names and the view signature, or ``None`` when
    the thread has no projection. Callers that must not reuse a view they did
    not verify compare the signature with the one they recorded.
    """
    paths = get_thread_skill_projection_paths(storage, thread_id, projection_user_id=projection_user_id)
    if not paths.public.parent.exists():
        return None
    return projected_skill_names(paths), thread_skill_view_signature(paths)


@contextmanager
def _hold_process_lock(key: Path, *, deadline: float | None, check=None) -> Iterator[None]:
    with _locks_guard:
        entry = _process_locks.get(key)
        if entry is None:
            entry = _ProcessLockEntry(threading.RLock())
            _process_locks[key] = entry
        # Count waiters before releasing the guard so they share one lock with later callers.
        entry.refcount += 1

    process_lock = entry.lock
    try:
        while not process_lock.acquire(timeout=0.05):
            if check:
                check()
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("Skill projection lock timeout")
        try:
            yield
        finally:
            process_lock.release()
    finally:
        with _locks_guard:
            entry.refcount -= 1
            if entry.refcount == 0 and _process_locks.get(key) is entry:
                _process_locks.pop(key)


@contextmanager
def _projection_lock(root: Path, *, timeout: float | None = None, check=None) -> Iterator[None]:
    """Serialize projection replacement in-process and across POSIX workers."""
    lock_path = root.parent / f".{root.name}.projection.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    key = lock_path.resolve()
    deadline = None if timeout is None else time.monotonic() + timeout
    with _hold_process_lock(key, deadline=deadline, check=check):
        held = getattr(_held_projection_locks, "paths", None)
        if held is None:
            held = _held_projection_locks.paths = set()
        if key in held:
            # Opening and flocking a second descriptor deadlocks even though
            # the in-process RLock is reentrant. Nested readers share the fd.
            yield
            return
        with lock_path.open("a", encoding="utf-8") as lock_file:

            def acquire_region() -> None:
                if fcntl is not None:
                    fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:  # pragma: no cover - Windows
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)

            retry_until_locked(
                acquire_region,
                interval=0.02,
                deadline=deadline,
                sleep=time.sleep,
                monotonic=time.monotonic,
                check=check,
                timeout_message="Skill projection lock timeout",
            )
            held.add(key)
            try:
                yield
            finally:
                held.remove(key)
                if fcntl is not None:
                    fcntl.flock(lock_file, fcntl.LOCK_UN)
                else:  # pragma: no cover - Windows
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)


def _copy_into_view(source: str, target: str, *, follow_symlinks: bool = True) -> str:
    # Always copy. Hardlinks share the source inode, so a LocalSandbox bash
    # write through the projected view would mutate the canonical skill file.
    # Isolation must live in the projection itself; PathMapping.read_only is
    # only enforced by write_file / update_file, not execute_command.
    shutil.copy2(source, target, follow_symlinks=follow_symlinks)
    return target


def _validate_projected_skill_symlinks(source: Path) -> None:
    """Reject links that would escape a policy-scoped skill package.

    Relative links to support files inside the same package remain useful and
    resolve inside the copied projection. Absolute links would keep pointing at
    the canonical host tree, and links outside the package could expose an
    omitted skill, so both fail closed before any live view is changed.
    """
    package_root = source.resolve(strict=True)
    for current_root, dir_names, file_names in os.walk(source, followlinks=False):
        current = Path(current_root)
        for name in (*dir_names, *file_names):
            path = current / name
            if not path.is_symlink():
                continue
            raw_target = Path(os.readlink(path))
            if raw_target.is_absolute():
                raise ValueError(f"Policy-scoped skill contains an absolute symlink: {path}")
            try:
                resolved_target = path.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise ValueError(f"Policy-scoped skill contains an invalid symlink: {path}") from exc
            if not resolved_target.is_relative_to(package_root):
                raise ValueError(f"Policy-scoped skill symlink escapes its package: {path}")


def _stage_skill(
    source: Path,
    target: Path,
    nested_skill_roots: set[Path],
    *,
    enforce_symlink_boundary: bool = False,
) -> None:
    if enforce_symlink_boundary:
        _validate_projected_skill_symlinks(source)

    def _exclude_nested_skills(current: str, names: list[str]) -> list[str]:
        relative_root = Path(current).relative_to(source)
        return [name for name in names if relative_root / name in nested_skill_roots]

    shutil.copytree(
        source,
        target,
        copy_function=_copy_into_view,
        symlinks=True,
        ignore=_exclude_nested_skills,
        dirs_exist_ok=True,
    )


def _path_kind(path: Path) -> str:
    if path.is_symlink():
        return "symlink"
    if path.is_dir():
        return "directory"
    return "file"


def _tree_entries(root: Path) -> dict[Path, str]:
    entries: dict[Path, str] = {}
    for current_root, dir_names, file_names in os.walk(root, followlinks=False):
        current = Path(current_root)
        for name in dir_names:
            path = current / name
            entries[path.relative_to(root)] = _path_kind(path)
        dir_names[:] = [name for name in dir_names if not (current / name).is_symlink()]
        for name in file_names:
            path = current / name
            entries[path.relative_to(root)] = _path_kind(path)
    return entries


def _remove_projection_entry(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _validate_projection_relative_path(relative_path: Path) -> None:
    if relative_path.is_absolute() or not relative_path.parts or any(part in {"", ".", ".."} for part in relative_path.parts):
        raise ValueError("Projection removal path must identify a package within its category root")


def _remove_projection_relative(root: Path, relative_path: Path) -> None:
    """Remove a projected package without following a drifted namespace symlink."""
    current = root
    parts = relative_path.parts
    for index, part in enumerate(parts):
        current /= part
        if current.is_symlink():
            current.unlink()
            return
        # A namespace component that exists as a regular file means the
        # projection was externally replaced (drifted). Fail closed on every
        # platform: os.unlink() reports this as ENOTDIR on POSIX but ENOENT
        # on Windows, where unlink(missing_ok=True) swallows the ENOENT.
        if index < len(parts) - 1 and current.exists() and not current.is_dir():
            raise NotADirectoryError(errno.ENOTDIR, f"Projection namespace drifted to a file: {current}")
    _remove_projection_entry(current)


def _sync_staged_category(root: Path, staging: Path) -> None:
    root = extended_length_path(root)
    staging = extended_length_path(staging)
    desired = _tree_entries(staging)
    live = _tree_entries(root)

    for relative_path, live_kind in sorted(live.items(), key=lambda item: len(item[0].parts), reverse=True):
        if desired.get(relative_path) != live_kind:
            _remove_projection_entry(root / relative_path)

    for relative_path, kind in sorted(desired.items(), key=lambda item: len(item[0].parts)):
        if kind == "directory":
            (root / relative_path).mkdir(parents=True, exist_ok=True)

    for relative_path, kind in desired.items():
        if kind == "directory":
            continue
        target = root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        (staging / relative_path).replace(target)


def _replace_category(
    root: Path,
    desired: dict[Path, Skill],
    skill_boundaries: set[Path],
    *,
    enforce_symlink_boundary: bool = False,
) -> None:
    """Reconcile entries beneath a stable category root without blanking it."""
    extended_length_path(root).mkdir(parents=True, exist_ok=True)
    staging_parent = extended_length_path(root.parent)
    with tempfile.TemporaryDirectory(prefix=f".{root.name}.projection-", dir=staging_parent) as staging_dir:
        staging = Path(staging_dir)
        for relative_path, skill in desired.items():
            nested_roots = {boundary.relative_to(relative_path) for boundary in skill_boundaries if boundary != relative_path and boundary.is_relative_to(relative_path)}
            _stage_skill(
                skill.skill_dir,
                staging / relative_path,
                nested_roots,
                enforce_symlink_boundary=enforce_symlink_boundary,
            )
        _sync_staged_category(root, staging)


def _clear_category(root: Path) -> None:
    root = extended_length_path(root)
    root.mkdir(parents=True, exist_ok=True)
    for path in root.iterdir():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()


def _clear_projection_scope(scope_root: Path, *category_roots: Path) -> None:
    for category_root in category_roots:
        _clear_category(category_root)
    extended_length_path(_manifest_path(scope_root)).unlink(missing_ok=True)


def _update_tree_digest(
    digest,
    root: Path,
    label: str,
    *,
    follow_package_directory_symlinks: bool = False,
) -> None:
    """Hash directory metadata (inode/mode/size/mtime), not file contents.

    Trade-off: fast enough to run on every sandbox acquire (O(files), no
    reads), but an external edit that preserves inode+size+mtime — unlikely,
    not zero-probability — is invisible to this signature and leaves the
    projection stale until the next explicit rebuild. Runtime writes through
    this codebase are covered regardless: the mutation path rebuilds under
    lock, and atomic-rename always changes the inode.

    Custom skill roots may contain an operator-managed package directory
    symlink. Follow only those links directly below the category root so
    changes in their external target tree invalidate the projection, while
    nested and unrelated symlinks remain boundary markers.
    """
    digest.update(f"root:{label}\0".encode())
    if not root.exists():
        digest.update(b"absent\0")
        return

    stack = [(root, Path("."))]
    while stack:
        current, relative_root = stack.pop()
        with os.scandir(current) as entries:
            ordered = sorted(entries, key=lambda entry: entry.name)
        child_dirs: list[tuple[Path, Path]] = []
        for entry in ordered:
            relative = relative_root / entry.name
            metadata = entry.stat(follow_symlinks=False)
            if entry.is_symlink():
                kind = "link"
                if follow_package_directory_symlinks and relative_root == Path(".") and entry.is_dir(follow_symlinks=True):
                    digest.update(f"{label}:{relative.as_posix()}:target:{Path(entry.path).resolve(strict=False)}\0".encode(errors="surrogatepass"))
                    child_dirs.append((Path(entry.path), relative))
            elif entry.is_dir(follow_symlinks=False):
                kind = "dir"
                child_dirs.append((Path(entry.path), relative))
            else:
                kind = "file"
            digest.update((f"{label}:{relative.as_posix()}:{kind}:{metadata.st_ino}:{metadata.st_mode}:{metadata.st_size}:{metadata.st_mtime_ns}\0").encode(errors="surrogatepass"))
        stack.extend(reversed(child_dirs))


def _extensions_state() -> dict:
    from deerflow.config.extensions_config import ExtensionsConfig

    config = ExtensionsConfig.from_file()
    return {name: state.model_dump(mode="json") for name, state in config.skills.items()}


def _source_signature(storage: SkillStorage, scope: str) -> str:
    digest = hashlib.sha256()
    host_root = storage.get_skills_root_path()
    if scope == "public":
        _update_tree_digest(digest, host_root / SkillCategory.PUBLIC.value, "public")
        state = {"extensions": _extensions_state()}
    elif scope == "user":
        user_custom_root = storage.get_user_custom_root()
        integration_root = storage.get_user_integrations_root()
        _update_tree_digest(
            digest,
            user_custom_root,
            "custom",
            follow_package_directory_symlinks=True,
        )
        _update_tree_digest(
            digest,
            host_root / SkillCategory.CUSTOM.value,
            "legacy",
            follow_package_directory_symlinks=True,
        )
        _update_tree_digest(digest, integration_root, "integrations")
        # CUSTOM/LEGACY/INTEGRATION visibility is the intersection of the
        # per-user state and the global extensions default, so both belong in
        # this signature.
        state = {
            "extensions": _extensions_state(),
            "user": storage._read_skill_states(),
        }
    else:  # pragma: no cover - internal invariant
        raise ValueError(f"Unknown skill projection scope: {scope}")
    digest.update(json.dumps(state, sort_keys=True, separators=(",", ":")).encode())
    return digest.hexdigest()


def _manifest_path(scope_root: Path) -> Path:
    return scope_root / ".projection-manifest.json"


def _read_manifest(scope_root: Path) -> dict | None:
    target = extended_length_path(_manifest_path(scope_root))
    try:
        value = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        # Discarding the manifest forces a full rebuild on the next ensure; log
        # once so "why did my projection rebuild" has an answer.
        logger.debug("Ignoring unreadable projection manifest %s: %s", _manifest_path(scope_root), exc)
        return None
    return value if isinstance(value, dict) else None


def _write_manifest(scope_root: Path, source_signature: str, view_signature: str | None = None) -> None:
    extended_scope_root = extended_length_path(scope_root)
    extended_scope_root.mkdir(parents=True, exist_ok=True)
    target = extended_length_path(_manifest_path(scope_root))
    fd, temporary_name = tempfile.mkstemp(prefix=".projection-manifest-", suffix=".tmp", dir=extended_scope_root)
    temporary = Path(temporary_name)
    payload = {
        "version": _MANIFEST_VERSION,
        "source_signature": source_signature,
    }
    if view_signature is not None:
        payload["view_signature"] = view_signature
    try:
        stream = os.fdopen(fd, "w", encoding="utf-8")
        fd = None  # The file object now owns the descriptor.
        with stream:
            json.dump(payload, stream, sort_keys=True)
        temporary.replace(target)
    except BaseException:
        cleanup_failed_atomic_write(temporary, fd)
        raise


def _thread_view_signature(paths: SkillProjectionPaths) -> str:
    """Sign projected bytes/layout without NFS-sensitive inode/size/timestamps.

    Unlike source/shared-view metadata checks, this reads every projected file
    in bounded chunks. That cost preserves next-acquire repair of sandbox edits
    without recopying the whole view when only filesystem metadata settles.
    Symlinks are signed as links, never opened; special files are not read.
    """
    digest = hashlib.sha256()
    for category in ("public", "custom", "legacy", "integrations"):
        digest.update(f"root:{category}\0".encode())
        stack = [(extended_length_path(getattr(paths, category)), Path("."))]
        while stack:
            current, relative_root = stack.pop()
            with os.scandir(current) as entries:
                ordered = sorted(entries, key=lambda entry: entry.name)
            child_dirs: list[tuple[Path, Path]] = []
            for entry in ordered:
                relative = relative_root / entry.name
                if entry.is_symlink():
                    value = ["link", os.readlink(entry.path)]
                elif entry.is_dir(follow_symlinks=False):
                    value = ["dir"]
                    child_dirs.append((Path(entry.path), relative))
                elif entry.is_file(follow_symlinks=False):
                    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                    fd = os.open(entry.path, flags)
                    try:
                        metadata = os.fstat(fd)
                        if not stat.S_ISREG(metadata.st_mode):
                            raise ValueError(f"Projected skill file changed type: {entry.path}")
                        with os.fdopen(fd, "rb", closefd=False) as stream:
                            content = hashlib.file_digest(stream, "sha256").hexdigest()
                        value = ["file", content, metadata.st_mode & 0o111]
                    finally:
                        os.close(fd)
                else:
                    value = ["special", stat.S_IFMT(entry.stat(follow_symlinks=False).st_mode)]
                digest.update(json.dumps([category, relative.as_posix(), value], separators=(",", ":")).encode())
            stack.extend(reversed(child_dirs))
    return digest.hexdigest()


def _view_signature(paths: SkillProjectionPaths, scope: str) -> str:
    if scope == "thread":
        return _thread_view_signature(paths)
    digest = hashlib.sha256()
    if scope == "public":
        _update_tree_digest(digest, paths.public, "public_view")
    elif scope == "user":
        _update_tree_digest(digest, paths.custom, "custom_view")
        _update_tree_digest(digest, paths.legacy, "legacy_view")
        _update_tree_digest(digest, paths.integrations, "integrations_view")
    else:  # pragma: no cover - internal invariant
        raise ValueError(f"Unknown skill projection scope: {scope}")
    return digest.hexdigest()


def _thread_source_signature(
    storage: SkillStorage,
    allowed_skills: set[str] | None,
) -> str:
    """Sign every input that changes a thread's effective skill view."""
    digest = hashlib.sha256()
    digest.update(f"policy-version:{_THREAD_PROJECTION_POLICY_VERSION}\0".encode())
    host_root = storage.get_skills_root_path()
    digest.update(f"host-root:{host_root}\0".encode())
    if getattr(storage, "user_id", None) is None:
        # Local request catalogs keep every category under their own host root.
        for category in SkillCategory:
            _update_tree_digest(digest, host_root / category.value, category.value, follow_package_directory_symlinks=True)
        digest.update(json.dumps(_extensions_state(), sort_keys=True, separators=(",", ":")).encode())
    else:
        digest.update(f"public:{_source_signature(storage, 'public')}\0".encode())
        digest.update(f"user:{_source_signature(storage, 'user')}\0".encode())
    policy = None if allowed_skills is None else sorted(allowed_skills)
    digest.update(json.dumps(policy, separators=(",", ":"), ensure_ascii=True).encode())
    return digest.hexdigest()


def _thread_projection_is_fresh(
    storage: SkillStorage,
    paths: SkillProjectionPaths,
    allowed_skills: set[str] | None,
) -> bool:
    scope_root = paths.public.parent
    if not all(path.is_dir() for path in (paths.public, paths.custom, paths.legacy, paths.integrations)):
        return False
    manifest_before = _read_manifest(scope_root)
    if manifest_before is None or manifest_before.get("version") != _MANIFEST_VERSION:
        return False
    source_sig = _thread_source_signature(storage, allowed_skills)
    if manifest_before.get("source_signature") != source_sig:
        return False
    # Thread view metadata can settle after a rebuild on shared storage. Check
    # bytes/layout instead, retaining repair of out-of-band edits on any FS.
    view_sig = _view_signature(paths, "thread")
    manifest_after = _read_manifest(scope_root)
    return manifest_before == manifest_after and manifest_before.get("view_signature") == view_sig


def _load_public_skills(storage: SkillStorage, *, enabled_only: bool) -> list[Skill]:
    from deerflow.config.extensions_config import ExtensionsConfig

    public_root = storage.get_skills_root_path() / SkillCategory.PUBLIC.value
    if not public_root.is_dir():
        return []
    extensions = ExtensionsConfig.from_file()
    skills: list[Skill] = []
    for current_root, dir_names, file_names in os.walk(public_root, followlinks=True):
        dir_names[:] = sorted(name for name in dir_names if not name.startswith("."))
        if SKILL_MD_FILE not in file_names:
            continue
        # Match the runtime loader: nested SKILL.md files inside a package are
        # support data, not independently configurable skills.
        dir_names.clear()
        skill_file = Path(current_root) / SKILL_MD_FILE
        skill = parse_skill_file(
            skill_file,
            category=SkillCategory.PUBLIC,
            relative_path=skill_file.parent.relative_to(public_root),
        )
        if skill is None:
            continue
        enabled = extensions.is_skill_enabled(skill.name, SkillCategory.PUBLIC.value)
        if not enabled_only or enabled:
            skills.append(skill)
    return skills


def _by_relative_path(skills: list[Skill], category: SkillCategory) -> dict[Path, Skill]:
    return {skill.relative_path: skill for skill in skills if skill.category == category}


def _category_boundaries(skills: list[Skill], category: SkillCategory) -> set[Path]:
    return {skill.relative_path for skill in skills if skill.category == category}


def _rebuild_public_locked(storage: SkillStorage, paths: SkillProjectionPaths) -> None:
    scope_root = paths.public.parent
    try:
        for _attempt in range(_MAX_REBUILD_ATTEMPTS):
            before = _source_signature(storage, "public")
            all_public_skills = _load_public_skills(storage, enabled_only=False)
            enabled_public_skills = _load_public_skills(storage, enabled_only=True)
            _replace_category(
                paths.public,
                _by_relative_path(enabled_public_skills, SkillCategory.PUBLIC),
                _category_boundaries(all_public_skills, SkillCategory.PUBLIC),
            )
            after = _source_signature(storage, "public")
            if before == after:
                _write_manifest(scope_root, after, _view_signature(paths, "public"))
                return
        raise RuntimeError("Public skills changed repeatedly while rebuilding the sandbox projection")
    except Exception:
        _clear_projection_scope(scope_root, paths.public)
        raise


def _rebuild_user_locked(storage: SkillStorage, paths: SkillProjectionPaths) -> None:
    scope_root = paths.custom.parent
    try:
        for _attempt in range(_MAX_REBUILD_ATTEMPTS):
            before = _source_signature(storage, "user")
            all_user_skills = storage.load_skills(enabled_only=False)
            enabled_user_skills = [skill for skill in all_user_skills if skill.enabled]
            _replace_category(
                paths.custom,
                _by_relative_path(enabled_user_skills, SkillCategory.CUSTOM),
                _category_boundaries(all_user_skills, SkillCategory.CUSTOM),
            )
            _replace_category(
                paths.legacy,
                _by_relative_path(enabled_user_skills, SkillCategory.LEGACY),
                _category_boundaries(all_user_skills, SkillCategory.LEGACY),
            )
            _replace_category(
                paths.integrations,
                _by_relative_path(enabled_user_skills, SkillCategory.INTEGRATION),
                _category_boundaries(all_user_skills, SkillCategory.INTEGRATION),
            )
            after = _source_signature(storage, "user")
            if before == after:
                _write_manifest(scope_root, after, _view_signature(paths, "user"))
                return
        raise RuntimeError("User skills changed repeatedly while rebuilding the sandbox projection")
    except Exception:
        _clear_projection_scope(scope_root, paths.custom, paths.legacy, paths.integrations)
        raise


def _rebuild_thread_locked(
    storage: SkillStorage,
    paths: SkillProjectionPaths,
    allowed_skills: set[str] | None,
) -> None:
    """Rebuild one thread's effective view, removing old authority first.

    Category roots stay inode-stable for live bind mounts. Clearing all four
    before repopulating is deliberately fail-closed: concurrent readers may
    briefly observe fewer allowed skills, but never a skill removed by the new
    policy.
    """
    scope_root = paths.public.parent
    category_roots = (paths.public, paths.custom, paths.legacy, paths.integrations)
    try:
        for _attempt in range(_MAX_REBUILD_ATTEMPTS):
            before = _thread_source_signature(storage, allowed_skills)
            # User-scoped loading performs the same name-shadow resolution as
            # prompt discovery. Use that effective catalog for every category;
            # independently loading public skills would expose both copies when
            # a custom or integration skill shadows a built-in skill by name.
            all_effective_skills = storage.load_skills(enabled_only=False)
            enabled_skills = [skill for skill in all_effective_skills if skill.enabled]
            if allowed_skills is not None:
                enabled_skills = [skill for skill in enabled_skills if skill.name in allowed_skills]

            # Revoke the previous policy before exposing any part of the new
            # one. The enclosing cross-process lock serializes competing runs.
            _clear_projection_scope(scope_root, *category_roots)
            _replace_category(
                paths.public,
                _by_relative_path(enabled_skills, SkillCategory.PUBLIC),
                _category_boundaries(all_effective_skills, SkillCategory.PUBLIC),
                enforce_symlink_boundary=True,
            )
            _replace_category(
                paths.custom,
                _by_relative_path(enabled_skills, SkillCategory.CUSTOM),
                _category_boundaries(all_effective_skills, SkillCategory.CUSTOM),
                enforce_symlink_boundary=True,
            )
            _replace_category(
                paths.legacy,
                _by_relative_path(enabled_skills, SkillCategory.LEGACY),
                _category_boundaries(all_effective_skills, SkillCategory.LEGACY),
                enforce_symlink_boundary=True,
            )
            _replace_category(
                paths.integrations,
                _by_relative_path(enabled_skills, SkillCategory.INTEGRATION),
                _category_boundaries(all_effective_skills, SkillCategory.INTEGRATION),
                enforce_symlink_boundary=True,
            )
            after = _thread_source_signature(storage, allowed_skills)
            if before == after:
                _write_manifest(scope_root, after, _view_signature(paths, "thread"))
                return
        raise RuntimeError("Skills changed repeatedly while rebuilding the thread sandbox projection")
    except Exception:
        _clear_projection_scope(scope_root, *category_roots)
        raise


def ensure_thread_skill_projection(
    storage: SkillStorage,
    thread_id: str,
    allowed_skills: set[str] | None,
    *,
    projection_user_id: str | None = None,
) -> SkillProjectionPaths | None:
    from deerflow.skills.mutations.guard import managed_global_read, managed_read

    # Global -> owner -> thread. No fresh-view fast path bypasses recovery.
    with managed_global_read(storage):
        with managed_read(storage):
            return _ensure_thread_skill_projection(storage, thread_id, allowed_skills, projection_user_id=projection_user_id)


def _ensure_thread_skill_projection(
    storage: SkillStorage,
    thread_id: str,
    allowed_skills: set[str] | None,
    *,
    projection_user_id: str | None = None,
) -> SkillProjectionPaths | None:
    """Ensure the filesystem view for one run's effective Agent skill policy.

    ``None`` keeps the existing shared projection for threads that have never
    needed policy isolation. Once a thread has a scoped view, later unrestricted
    runs rebuild that same stable mount with all enabled skills so switching
    agents cannot leave the thread accidentally restricted. An explicit
    projection owner selects the request catalog even without an allowlist.
    """
    paths = get_thread_skill_projection_paths(storage, thread_id, projection_user_id=projection_user_id)
    scope_root = paths.public.parent
    if projection_user_id is None and allowed_skills is None and not scope_root.exists():
        return None

    try:
        fresh = _thread_projection_is_fresh(storage, paths, allowed_skills)
    except Exception:
        fresh = False
    if fresh:
        return paths

    with _projection_lock(scope_root):
        try:
            if not _thread_projection_is_fresh(storage, paths, allowed_skills):
                _rebuild_thread_locked(storage, paths, allowed_skills)
        except Exception:
            _clear_projection_scope(
                scope_root,
                paths.public,
                paths.custom,
                paths.legacy,
                paths.integrations,
            )
            raise
    return paths


def rebuild_skill_projections(
    storage: SkillStorage,
    *,
    include_public: bool = True,
    include_user: bool = True,
) -> SkillProjectionPaths:
    from deerflow.skills.mutations.guard import managed_global_read, managed_read

    with managed_global_read(storage):
        with managed_read(storage):
            return _rebuild_skill_projections(storage, include_public=include_public, include_user=include_user)


def _rebuild_skill_projections(
    storage: SkillStorage,
    *,
    include_public: bool = True,
    include_user: bool = True,
) -> SkillProjectionPaths:
    """Rebuild enabled-only projection scopes visible through ``storage``."""
    paths = get_skill_projection_paths(storage)
    user_id = getattr(storage, "user_id", None)
    if include_public:
        with _projection_lock(paths.public.parent):
            _rebuild_public_locked(storage, paths)
    if include_user and user_id is not None:
        with _projection_lock(paths.custom.parent):
            _rebuild_user_locked(storage, paths)

    return paths


def _public_projection_is_fresh(storage: SkillStorage, paths: SkillProjectionPaths) -> bool:
    if not paths.public.is_dir():
        return False
    manifest_before = _read_manifest(paths.public.parent)
    if manifest_before is None or manifest_before.get("version") != _MANIFEST_VERSION:
        return False
    source_sig = _source_signature(storage, "public")
    view_sig = _view_signature(paths, "public")
    manifest_after = _read_manifest(paths.public.parent)
    return manifest_before == manifest_after and manifest_before.get("source_signature") == source_sig and manifest_before.get("view_signature") == view_sig


def ensure_skill_projections(storage: SkillStorage) -> SkillProjectionPaths:
    from deerflow.skills.mutations.guard import managed_global_read, managed_read

    with managed_global_read(storage):
        with managed_read(storage):
            return _ensure_skill_projections(storage)


def _ensure_skill_projections(storage: SkillStorage) -> SkillProjectionPaths:
    """Repair stale projection scopes, otherwise leave their inodes untouched."""
    paths = get_skill_projection_paths(storage)

    try:
        public_is_fresh = _public_projection_is_fresh(storage, paths)
    except Exception:
        # Re-check under the mutation lock before failing closed. A concurrent
        # writer may have exposed a transient source/manifest state.
        public_is_fresh = False
    if not public_is_fresh:
        with _projection_lock(paths.public.parent):
            try:
                if not _public_projection_is_fresh(storage, paths):
                    _rebuild_public_locked(storage, paths)
            except Exception:
                _clear_projection_scope(paths.public.parent, paths.public)
                raise

    if getattr(storage, "user_id", None) is not None:
        with _projection_lock(paths.custom.parent):
            try:
                manifest = _read_manifest(paths.custom.parent)
                source_sig = _source_signature(storage, "user")
                view_sig = _view_signature(paths, "user")
                if (
                    not paths.custom.is_dir()
                    or not paths.legacy.is_dir()
                    or not paths.integrations.is_dir()
                    or manifest is None
                    or manifest.get("version") != _MANIFEST_VERSION
                    or manifest.get("source_signature") != source_sig
                    or manifest.get("view_signature") != view_sig
                ):
                    _rebuild_user_locked(storage, paths)
            except Exception:
                _clear_projection_scope(paths.custom.parent, paths.custom, paths.legacy, paths.integrations)
                raise
    return paths


@contextmanager
def skill_projection_mutation(
    storage: SkillStorage,
    scope: str,
    *,
    remove: tuple[tuple[SkillCategory, Path], ...] = (),
    remove_names: tuple[str, ...] = (),
    mutation_names: tuple[str, ...] = (),
) -> Iterator[None]:
    """Hold a projection scope lock across a source/state mutation."""
    if not isinstance(storage.get_skills_root_path(), Path):
        # Lightweight unit-test doubles sometimes return MagicMock here. The
        # SkillStorage contract requires a Path; real storage implementations
        # therefore never take this compatibility branch.
        yield
        return
    paths = get_skill_projection_paths(storage)
    if scope == "public":
        scope_root = paths.public.parent
        category_roots = {SkillCategory.PUBLIC: paths.public}

        def rebuild() -> None:
            _rebuild_public_locked(storage, paths)

    elif scope == "user":
        scope_root = paths.custom.parent
        category_roots = {
            SkillCategory.CUSTOM: paths.custom,
            SkillCategory.LEGACY: paths.legacy,
            SkillCategory.INTEGRATION: paths.integrations,
        }

        def rebuild() -> None:
            _rebuild_user_locked(storage, paths)

    else:
        raise ValueError(f"Unknown skill projection scope: {scope}")

    removals: set[tuple[Path, Path]] = set()
    for category, relative_path in remove:
        root = category_roots.get(category)
        if root is None:
            raise ValueError(f"Skill category {category.value!r} does not belong to projection scope {scope!r}")
        _validate_projection_relative_path(relative_path)
        removals.add((root, relative_path))

    from deerflow.skills.mutations.guard import managed_name_writes

    with managed_name_writes(storage, mutation_names), _projection_lock(scope_root):
        if remove_names:
            names = set(remove_names)
            skills = _load_public_skills(storage, enabled_only=False) if scope == "public" else storage.load_skills(enabled_only=False)
            for skill in skills:
                root = category_roots.get(skill.category)
                if skill.name not in names or root is None:
                    continue
                _validate_projection_relative_path(skill.relative_path)
                removals.add((root, skill.relative_path))

        try:
            _manifest_path(scope_root).unlink(missing_ok=True)
            for root, relative_path in removals:
                _remove_projection_relative(root, relative_path)
            from deerflow.skills.mutations.guard import managed_writer

            with managed_writer(storage, mutation_names):
                yield
            rebuild()
        except Exception:
            _clear_projection_scope(scope_root, *category_roots.values())
            raise


def ensure_public_skill_projection(*, app_config=None) -> bool:
    """Ensure the global public view during boot without scanning user data.

    User projections are repaired lazily by sandbox acquire. Eagerly rebuilding
    every historical user would make gateway readiness scale with tenant count,
    while providing no additional safety before that user's next acquire.
    """
    from deerflow.config import get_app_config
    from deerflow.config.paths import get_paths
    from deerflow.skills.storage import get_or_new_skill_storage

    try:
        config = app_config or get_app_config()
        public_storage = get_or_new_skill_storage(app_config=config)
        ensure_skill_projections(public_storage)
    except Exception:
        logger.warning("Failed to ensure the public skill projection during boot; clearing it until a sandbox acquire self-heals it", exc_info=True)
        try:
            paths = get_paths()
            with _projection_lock(paths.public_skills_view_dir.parent):
                _clear_projection_scope(paths.public_skills_view_dir.parent, paths.public_skills_view_dir)
        except Exception:
            logger.error("Failed to clear the public skill projection after a boot-time error", exc_info=True)
        return False
    return True


@contextmanager
def skill_projection_read_lock(storage: SkillStorage, *, timeout: float = 5.0, check=None) -> Iterator[None]:
    """Bounded, non-mutating acquisition of the existing user projection lock."""
    root = (storage.get_skills_root_path() / "custom") if getattr(storage, "user_id", None) is None else get_skill_projection_paths(storage).custom.parent
    with _projection_lock(root, timeout=timeout, check=check):
        yield
