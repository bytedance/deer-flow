"""Managed Lark/Feishu CLI integration support.

The integration installs the official ``lark-*`` AI-agent skills into a
global read-only managed integration skill directory. It deliberately
does not use the ordinary custom-skill archive path: this is a trusted,
versioned first-party integration package, not user-authored mutable content.

Version resolution & integrity
-------------------------------
The installed skill-pack version follows the Gateway runtime ``lark-cli``
binary version (``lark-cli --version``). This keeps the managed skills aligned
with the server-side CLI that will execute them. ``FALLBACK_LARK_CLI_VERSION``
matches the Dockerfile/npm pin and is used only when the runtime binary is
unavailable or does not report a parseable version.

Integrity is enforced without pinning a per-version archive byte hash (GitHub
does not guarantee source-archive bytes are stable across their internal git
upgrades, and pinning conflicts with tracking latest). Instead:

* the download source is fixed to the official GitHub host over HTTPS and the
  version only comes from the Gateway runtime CLI version or the pinned
  fallback (no external URL injection);
* every archive member passes structural guards (zip-slip / symlink /
  executable-binary / size / required-skill completeness / ``SKILL.md`` parse);
* a **content** SHA-256 over the extracted skill tree, after DeerFlow's shared
  guidance is injected, is recorded in the manifest, so a reinstall whose
  effective skill content changed is detectable/auditable even when GitHub
  re-packs identical content with different archive bytes.

Runtime coupling: the npm-installed ``lark-cli`` binary version is pinned in
``backend/Dockerfile`` (``ARG LARK_CLI_NPM_VERSION``) and
``docker/docker-compose*.yaml`` as a bootstrap fallback. The admin install path
also manages a writable DeerFlow-owned Gateway CLI under
``.deer-flow/integrations/lark-cli/gateway-cli`` and prefers it over the system
PATH, so users do not need to run terminal installation commands. Reinstalling
the integration refreshes both the managed Gateway CLI and the skill pack to the
same version when network access is available. ``get_lark_integration_status``
surfaces ``latest_available_version`` and ``runtime_version_mismatch`` for
operators, and ``test_python_and_docker_lark_cli_versions_match`` pins the
fallback constant to the Dockerfile ARG so packaged deployments do not silently
diverge.
"""

from __future__ import annotations

import csv
import ctypes
import hashlib
import io
import json
import logging
import os
import posixpath
import re
import shutil
import signal
import stat
import struct
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager, suppress
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4
from weakref import WeakValueDictionary

from deerflow.utils.file_lock import retry_until_locked

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]
    import msvcrt

from deerflow.config.app_config import AppConfig
from deerflow.config.paths import Paths, get_paths
from deerflow.integrations.lark_broker import LARK_BROKER_URL_ENV
from deerflow.sandbox.catalog import LarkCliRuntimeMode, resolve_sandbox_capabilities
from deerflow.skills.frontmatter import split_skill_markdown
from deerflow.skills.installer import is_symlink_member, is_unsafe_zip_member
from deerflow.skills.package_files import EXEC_SNIFF_BYTES, is_executable_binary_prefix
from deerflow.skills.parser import parse_skill_file
from deerflow.skills.permissions import make_skill_tree_sandbox_readable
from deerflow.skills.types import SKILL_MD_FILE, SkillCategory
from deerflow.utils.atomic_write import cleanup_failed_atomic_write

logger = logging.getLogger(__name__)

INTEGRATION_ID = "lark-cli"
# Matches the Gateway image/npm pin. Used when the runtime binary is unavailable
# or reports an unparsable version.
FALLBACK_LARK_CLI_VERSION = "v1.0.65"
LARK_CLI_NPM_VERSION = FALLBACK_LARK_CLI_VERSION.removeprefix("v")
LARK_CLI_NPM_PACKAGE = "@larksuite/cli"
# ``lark-cli`` is a native binary (installed by the npm package's Node wrapper)
# and npm itself always write UTF-8 to a pipe, so every capture of their output
# must be decoded as UTF-8 rather than with the host locale. On a host whose ANSI
# code page is not UTF-8 (cp936, cp1252) the locale decode silently mangles every
# non-ASCII field -- ``auth status --json`` reports a CJK ``userName``, documents
# titles come back garbled -- and can kill the pipe reader thread outright when a
# byte sequence is invalid in the code page, leaving ``stdout`` as ``None``.
LARK_CLI_SUBPROCESS_ENCODING = "utf-8"
LARK_CLI_GITHUB_REPO = "larksuite/cli"
LARK_CLI_LATEST_RELEASE_API = f"https://api.github.com/repos/{LARK_CLI_GITHUB_REPO}/releases/latest"
LARK_CLI_SOURCE_ARCHIVE_ENV = "DEER_FLOW_LARK_CLI_SKILLS_ARCHIVE"
LARK_CLI_SANDBOX_RUNTIME_SOURCE_ENV = "DEER_FLOW_LARK_CLI_SANDBOX_RUNTIME_DIR"
LARK_CLI_DOWNLOAD_TIMEOUT_SECONDS = 60
LARK_CLI_NPM_INSTALL_TIMEOUT_SECONDS = 180
LARK_HTTP_TIMEOUT_SECONDS = 20
LARK_CONFIG_POLL_TIMEOUT_SECONDS = 45
LARK_AUTH_COMPLETE_DEFAULT_WAIT_SECONDS = 45
LARK_AUTH_COMPLETE_MIN_WAIT_SECONDS = 5
LARK_AUTH_COMPLETE_MAX_WAIT_SECONDS = 45
LARK_CLI_LATEST_VERSION_TTL_SECONDS = 3600
LARK_CLI_MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
LARK_CLI_MAX_EXTRACTED_BYTES = 256 * 1024 * 1024
LARK_CLI_MAX_RUNTIME_ASSET_BYTES = 128 * 1024 * 1024
LARK_CLI_MANIFEST_FILE = ".deerflow-lark-cli-manifest.json"
LARK_CLI_SANDBOX_CONFIG_DIR = "/mnt/integrations/lark-cli/config"
LARK_CLI_SANDBOX_LOCKS_DIR = f"{LARK_CLI_SANDBOX_CONFIG_DIR}/locks"
LARK_CLI_SANDBOX_DATA_DIR = "/mnt/integrations/lark-cli/data"
LARK_CLI_SANDBOX_RUNTIME_DIR = "/mnt/integrations/lark-cli/runtime"
LARK_CLI_LINUX_ARCHES = ("amd64", "arm64")
LARK_CLI_RUNTIME_MANIFEST_FILE = ".deerflow-lark-cli-runtime.json"
LARK_CLI_FLOW_STATE_FILE = ".deerflow-lark-cli-flow.json"

# Pattern B (issue #4338): loopback URL the sandbox shim uses to reach the broker
# sidecar. LARK_BROKER_URL_ENV is imported from the broker module so the shim,
# server, and Gateway overlay share one source of truth.
LARK_BROKER_SANDBOX_URL = "http://127.0.0.1:8788"

# Arch-dispatch launcher for the sandbox runtime layout. Shared by the Gateway
# writer (`_write_lark_cli_sandbox_launcher`) and the `docker/lark-cli-init`
# init image so the two producers of `bin/lark-cli` never drift.
LARK_CLI_SANDBOX_LAUNCHER_SCRIPT = """#!/bin/sh
set -eu
case "$(uname -m)" in
  x86_64|amd64) arch=amd64 ;;
  aarch64|arm64) arch=arm64 ;;
  *) echo "Unsupported sandbox architecture: $(uname -m)" >&2; exit 126 ;;
esac
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec "$script_dir/../linux-$arch/lark-cli" "$@"
"""
_VERSION_TAG_RE = re.compile(r"v?\d+\.\d+\.\d+")
_DEERFLOW_LARK_SHARED_GUIDANCE_MARKER = "<!-- deerflow-lark-cli-auth-guidance-v3 -->"
_DEERFLOW_LARK_SHARED_GUIDANCE_LEGACY_MARKERS = ("<!-- deerflow-lark-cli-auth-guidance-v1 -->", "<!-- deerflow-lark-cli-auth-guidance-v2 -->")
_LARK_APP_REGISTRATION_PATH = "/oauth/v1/app/registration"

# The CLI owns the inventory. DeerFlow appends setup guidance to this one entry.
_LARK_SKILL_NAME = re.compile(r"lark-[a-z0-9]+(?:-[a-z0-9]+)*")
# Allow long installs to finish without waiting indefinitely on a stuck holder.
_INSTALL_LOCK_TIMEOUT_SECONDS = 15 * 60
_LARK_INSTALL_THREAD_LOCK = threading.Lock()
_LARK_RUNTIME_INSTALL_THREAD_LOCK = threading.Lock()
_LARK_CREDENTIAL_LOCKS_GUARD = threading.Lock()
_LARK_CREDENTIAL_LOCKS: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()
_LARK_HARDENING_LOCKS_GUARD = threading.Lock()
_LARK_HARDENING_LOCKS: WeakValueDictionary[str, threading.RLock] = WeakValueDictionary()


@dataclass(frozen=True)
class LarkCliProbe:
    available: bool
    path: str | None = None
    version: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class LarkAuthProbe:
    status: str
    message: str | None = None
    user: str | None = None
    verified: bool = False


@dataclass(frozen=True)
class LarkIntegrationStatus:
    installed: bool
    version: str
    manifest_version: str | None
    latest_available_version: str | None
    runtime_version_mismatch: bool
    app_configured: bool
    app_id: str | None
    app_brand: str | None
    skills_expected: int
    skills_installed: int
    installed_skills: tuple[str, ...]
    enabled_skills: tuple[str, ...]
    install_path: str
    cli: LarkCliProbe
    auth: LarkAuthProbe
    sandbox_runtime_mode: str = "none"
    sandbox_runtime_probed: bool = False
    sandbox_runtime_ready: bool = False
    sandbox_runtime_detail: str | None = None


@dataclass(frozen=True)
class LarkInstallResult:
    success: bool
    installed_skills: tuple[str, ...]
    status: LarkIntegrationStatus
    message: str


@dataclass(frozen=True)
class LarkConfigStartResult:
    verification_url: str
    device_code: str
    generation: str
    expires_in: int | None = None
    interval: int | None = None
    user_code: str | None = None
    brand: str = "feishu"


@dataclass(frozen=True)
class LarkConfigCompleteResult:
    success: bool
    status: LarkIntegrationStatus
    message: str
    generation: str


@dataclass(frozen=True)
class LarkAuthStartResult:
    verification_url: str
    device_code: str
    generation: str
    expires_in: int | None = None
    user_code: str | None = None
    hint: str | None = None


@dataclass(frozen=True)
class LarkAuthCompleteResult:
    success: bool
    status: LarkIntegrationStatus
    message: str


class LarkFlowSupersededError(ValueError):
    """Raised when a delayed integration flow is no longer current."""


def lark_integration_root(_user_id: str | None = None) -> Path:
    """Return the shared root for globally installed managed Lark skills.

    ``_user_id`` is accepted temporarily for source compatibility with the
    pre-global-install API; it does not influence the shared package path.
    """
    return get_paths().integration_skills_dir() / INTEGRATION_ID


def lark_manifest_path(user_id: str) -> Path:
    return lark_integration_root(user_id) / LARK_CLI_MANIFEST_FILE


def lark_skills_installed(user_id: str | None = None) -> bool:
    """Whether the managed Lark skill pack is installed.

    Mirrors the ``installed`` field of :func:`get_lark_integration_status`
    (manifest present and ``lark-shared`` extracted) without probing the CLI or
    auth. Used to decide whether a sandbox should request the lark-cli runtime.
    """
    root = lark_integration_root(user_id)
    manifest = _read_manifest(root)
    return "lark-shared" in _manifest_skill_names(manifest) and (root / "lark-shared" / SKILL_MD_FILE).is_file()


def lark_cli_config_dir(user_id: str) -> Path:
    return get_paths().user_dir(user_id) / "integrations" / INTEGRATION_ID / "config"


def lark_cli_data_dir(user_id: str) -> Path:
    return get_paths().user_dir(user_id) / "integrations" / INTEGRATION_ID / "data"


def _lark_cli_credential_root(user_id: str) -> Path:
    return get_paths().user_dir(user_id) / "integrations" / INTEGRATION_ID


def ensure_lark_cli_credential_tree(user_id: str, *, paths: Paths | None = None) -> None:
    """Harden the secret-bearing credential tree to owner-only.

    Windows uses a handle-relative walker (:func:`_ensure_and_harden_windows_credential_tree`):
    every descendant is opened/created relative to an already-open parent handle, so a pathname
    swap cannot redirect validation, the ACL update, or traversal for the duration of that
    hardening walk. This guarantee does not extend to a later pathname-based reopen by a
    credential consumer after ``ensure`` returns. POSIX keeps the ``lstat()``-before-descent
    walk and does not take the hardening lock (its share mode has no cross-process race).
    """
    paths = paths or get_paths()
    root = paths.user_dir(user_id) / "integrations" / INTEGRATION_ID
    if os.name == "nt":
        with _lark_hardening_lock(user_id, paths):
            _ensure_and_harden_windows_credential_tree(paths, root)
        return

    _reject_credential_reparse(root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    for required in (root / "config", root / "config" / "locks", root / "data"):
        _reject_credential_reparse(required)
        required.mkdir(parents=True, exist_ok=True, mode=0o700)
    _harden_posix_credential_tree(root)


def _ensure_and_harden_windows_credential_tree(paths: Paths, root: Path) -> None:
    """Create + harden the credential tree with handle-relative traversal (Windows).

    The trusted base is opened by name; every descendant is then opened/created
    *relative* to an already-open parent handle (``RootDirectory``). The walker never
    re-resolves a pathname, so a concurrent rename/replace of an ancestor or directory
    cannot redirect validation, the ACL update, or traversal to a swapped object.
    """
    owner_sid = _resolve_current_user_sid()
    pinned: list[_WindowsTreeHandle] = []
    try:
        chain = _credential_chain_paths(paths.base_dir, root)
        # The trusted base is the storage root; create it if absent, then open it
        # by name (it is deliberately allowed to be a reparse point).
        chain[0].mkdir(parents=True, exist_ok=True)
        base_handle = _open_windows_pinned(chain[0], access=_WINDOWS_PIN_ACCESS, reject_reparse=False)
        pinned.append(base_handle)

        # Pin the ancestor chain from the base down to the credential root.
        parent = base_handle
        for component in chain[1:]:
            is_root = component == chain[-1]
            access = _WINDOWS_HARDEN_ACCESS if is_root else _WINDOWS_PIN_ACCESS
            share = _WINDOWS_EXCLUSIVE_SHARE if is_root else _WINDOWS_NORMAL_SHARE
            parent = _open_or_create_dir_relative(parent, component.name, full_path=component, access=access, share=share)
            pinned.append(parent)
        root_handle = parent

        # Handle-relative hardening walk.
        _walk_and_harden_windows_handle(root, root_handle, owner_sid, root)
    finally:
        for handle in reversed(pinned):
            handle.close()


@contextmanager
def _private_lark_temp_dir(*, prefix: str, dir: Path | None = None):
    """Yield an empty, owner-only temp directory for secret-bearing work.

    The root is hardened (owner-only) *before* any child or credential is
    created, so ``config`` / ``data`` / snapshot directories and the secrets
    written or copied into them inherit the owner-only ACL boundary on Windows
    and the ``0700`` mode on POSIX.
    """
    with tempfile.TemporaryDirectory(prefix=prefix, dir=str(dir) if dir else None) as temp_dir:
        root = Path(temp_dir)
        # No credential has been written yet — establish the boundary first.
        _establish_private_directory_boundary(root)
        yield root


def _harden_posix_credential_tree(root: Path) -> None:
    def _chmod(path: Path, kind: str) -> None:
        path.chmod(0o700 if kind == "dir" else 0o600)

    _walk_and_harden(root, _chmod)


def _walk_and_harden(root: Path, apply_: Callable[[Path, str], None]) -> None:
    """Lstat-before-descent walk over *root* and each descendant (POSIX).

    Every path is validated with ``lstat()`` (symlink / reparse-point / unsupported
    type rejected) *before* applying permissions and descending, and we only
    ``iterdir()`` a path after it is confirmed to be a real directory.

    This is a best-effort static check, not a race-proof one: it does not pin the
    object, so a concurrent local principal could still swap a checked directory
    for a symlink between the ``lstat`` and a later permission apply / ``iterdir``.
    Windows intentionally uses :func:`_walk_and_harden_windows_handle`, which keeps
    validation, the ACL update, and traversal bound to the opened object (all descendant
    opens are relative to an already-open parent handle), so it does not depend on the
    pathname remaining stable.
    """
    pending: list[Path] = [root]
    while pending:
        path = pending.pop()
        try:
            kind = _credential_tree_path_kind(path)
            apply_(path, kind)
            if kind == "dir":
                pending.extend(path.iterdir())
        except FileNotFoundError:
            # Atomic publication may remove a descendant at any walk step.
            # Losing the root itself is a broken credential boundary.
            if path == root:
                raise


def _credential_tree_path_kind(path: Path) -> str:
    """Return ``"dir"`` or ``"file"`` for a safe real entry, else raise.

    Rejects any symlink and any Windows reparse point *before* the caller may
    descend, so a junction cannot redirect traversal outside the tree.
    """
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Lark CLI credential path must not be a symlink: {path}")
    if os.name == "nt" and (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"Lark CLI credential path must not be a reparse point: {path}")
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    if stat.S_ISREG(info.st_mode):
        return "file"
    raise ValueError(f"Unsupported file type in Lark CLI credential tree: {path}")


def _reject_reparse_stat(path: Path, info: os.stat_result) -> None:
    """Reject a symlink or Windows reparse point *path* with stat *info*."""
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Lark CLI credential path must not be a symlink: {path}")
    if os.name == "nt" and (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"Lark CLI credential path must not be a reparse point: {path}")


def _reject_credential_reparse(path: Path) -> None:
    """Reject an already-existing symlink / reparse point before ``mkdir``.

    ``mkdir(exist_ok=True)`` would accept an existing junction, so a reparse
    root or required directory must be rejected up front rather than after it is
    used. Non-existent paths are fine to create.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    _reject_reparse_stat(path, info)


def _resolve_current_user_sid() -> str:
    """Return the current process user's Windows SID, e.g. ``S-1-5-21-...``.

    ``whoami /user /fo csv /nh`` prints ``"<domain>\\<user>","<sid>"`` — the SID
    is the *second* CSV field — so we parse it with ``csv.reader`` rather than
    guessing a field position. SIDs are locale/display-name independent and
    are the single principal granted in the Windows allowlist below.
    """
    result = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        # whoami writes the account name in the console's ANSI code page, which does
        # not need to match the interpreter's encoding (e.g. UTF-8 mode on a Chinese Windows).
        # Without errors="replace" the decoder raises inside subprocess's reader
        # thread and leaves stdout as None. Only the SID (ASCII) and the CSV
        # delimiters matter here, so replacing the account name is harmless.
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"failed to resolve current Windows user SID: {result.stderr.strip() or result.stdout.strip()}")
    try:
        fields = next(csv.reader([result.stdout.strip()]))
    except (csv.Error, StopIteration) as exc:
        raise RuntimeError(f"unexpected whoami /user output: {result.stdout.strip()!r}") from exc
    if len(fields) < 2 or not fields[1].startswith("S-"):
        raise RuntimeError(f"unexpected whoami /user output: {result.stdout.strip()!r}")
    return fields[1]


def _windows_private_sddl(owner_sid: str, *, inheritable_full: bool) -> str:
    """SDDL for a protected owner-only descriptor that also transfers ownership.

    ``O:<owner SID>D:P(A;...;FA;;;<owner SID>)`` sets the security descriptor's
    owner to *owner_sid* and installs a protected DACL granting only *owner_sid*
    Full Access. The ``O:`` prefix is what lets the successor (attacker) lose
    implicit ``WRITE_DAC``.
    """
    ace = "(A;OICI;FA;;;" if inheritable_full else "(A;;FA;;;"
    return f"O:{owner_sid}D:P{ace}{owner_sid})"


def _windows_private_security_information() -> int:
    """Security-information flags: OWNER | DACL | PROTECTED_DACL."""
    return 0x00000001 | 0x00000004 | 0x80000000


# --- Handle-relative Windows credential-tree walker -------------------------
#
# The secret-bearing Lark CLI tree is hardened with *handle-relative* primitives.
# A ``no-FILE_SHARE_DELETE`` handle is not a rename barrier on its own (``os.rename``
# of a directory is authorized by the object's DELETE right or the parent's
# DELETE_CHILD, and does not require re-opening the directory for DELETE). So the
# walker never re-resolves a pathname at all: it opens the tree once, then
# enumerates and opens/creates every child *relative* to an already-open parent
# handle (``RootDirectory``), and inspects/hardens from the handle. A pathname
# swap can therefore not redirect the walker's validation, ACL update, or traversal.

_FILE_LIST_DIRECTORY = 0x0001  # == FILE_READ_DATA when the target is a file
_FILE_READ_ATTRIBUTES = 0x0080
_READ_CONTROL = 0x00020000
_WRITE_DAC = 0x00040000
_WRITE_OWNER = 0x00080000
_SYNCHRONIZE = 0x00100000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_WINDOWS_NORMAL_SHARE = _FILE_SHARE_READ | _FILE_SHARE_WRITE
# An exclusive (share=0) directory handle makes ``SetSecurityInfo`` skip automatic
# propagation of an inheritable ACE into existing children, so we can apply the final
# owner-only OI|CI DACL to a directory *before* walking its (as-yet-unvalidated) children.
_WINDOWS_EXCLUSIVE_SHARE = 0
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

# Ancestors are carried only to retain the opened object's identity so children can
# be opened *relative* to them via ``RootDirectory``; they are never hardened, so a
# read-only handle (attributes + synchronize) is enough.
_WINDOWS_PIN_ACCESS = _FILE_READ_ATTRIBUTES | _SYNCHRONIZE
# The credential root and its descendants get ``SetSecurityInfo`` on the open
# handle, so they additionally need read-control plus write-DAC / write-owner.
# Native Windows requires READ_CONTROL for this particular SetSecurityInfo path
# in addition to WRITE_DAC / WRITE_OWNER — verified empirically: omitting it
# yields ERROR_ACCESS_DENIED (WinError 5). ``FILE_LIST_DIRECTORY`` is needed on
# directory handles so ``GetFileInformationByHandleEx`` can enumerate them. We
# deliberately do *not* request ``FILE_READ_EA``.
_WINDOWS_HARDEN_ACCESS = _WINDOWS_PIN_ACCESS | _READ_CONTROL | _WRITE_DAC | _WRITE_OWNER | _FILE_LIST_DIRECTORY


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", wintypes.DWORD),
        ("ftCreationTime", wintypes.FILETIME),
        ("ftLastAccessTime", wintypes.FILETIME),
        ("ftLastWriteTime", wintypes.FILETIME),
        ("dwVolumeSerialNumber", wintypes.DWORD),
        ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD),
        ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD),
        ("nFileIndexLow", wintypes.DWORD),
    ]


class _WindowsFileInfo:
    """Attribute snapshot taken from an already-open handle."""

    def __init__(self, attributes: int, link_count: int) -> None:
        self.attributes = attributes
        self.link_count = link_count

    @property
    def reparse(self) -> bool:
        return bool(self.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)

    @property
    def is_dir(self) -> bool:
        return bool(self.attributes & stat.FILE_ATTRIBUTE_DIRECTORY)


def _create_windows_handle_no_follow(
    path: Path,
    *,
    access: int,
    share: int = _WINDOWS_NORMAL_SHARE,
) -> int:
    """Open *path* by name, never following a reparse point.

    ``FILE_FLAG_OPEN_REPARSE_POINT`` opens the reparse point itself rather than
    following it; ``FILE_FLAG_BACKUP_SEMANTICS`` lets a directory be opened as a
    handle. This is used only to open the trusted base; every descendant is opened
    relative to an already-open parent handle, so the walker does not depend on the
    pathname remaining stable.
    """
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    handle = kernel32.CreateFileW(
        str(path),
        access,
        share,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle is None or handle == _INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def _close_windows_handle(handle: int) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    if not kernel32.CloseHandle(handle):
        raise ctypes.WinError(ctypes.get_last_error())


def _windows_file_info_from_handle(handle: int) -> _WindowsFileInfo:
    """Read attributes of an already-open handle (never follows the pathname)."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]
    info = _BY_HANDLE_FILE_INFORMATION()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    return _WindowsFileInfo(info.dwFileAttributes, info.nNumberOfLinks)


@contextmanager
def _windows_private_security_parts(owner_sid: str, *, inheritable_full: bool) -> Iterator[tuple[ctypes.c_void_p, ctypes.c_void_p]]:
    """Build an owner + protected owner-only descriptor and yield ``(owner, dacl)``.

    *owner* and *dacl* point into the descriptor; the caller applies the security within
    this context, which releases the descriptor on exit.
    """
    sddl = _windows_private_sddl(owner_sid, inheritable_full=inheritable_full)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    descriptor = ctypes.c_void_p()
    size = wintypes.DWORD()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        dacl_present = wintypes.BOOL()
        dacl_defaulted = wintypes.BOOL()
        dacl = ctypes.c_void_p()
        advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
        advapi32.GetSecurityDescriptorDacl.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.BOOL),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.BOOL),
        ]
        if not advapi32.GetSecurityDescriptorDacl(descriptor, ctypes.byref(dacl_present), ctypes.byref(dacl), ctypes.byref(dacl_defaulted)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not dacl_present.value or not dacl.value:
            raise RuntimeError("private security descriptor has no DACL")

        owner_defaulted = wintypes.BOOL()
        owner = ctypes.c_void_p()
        advapi32.GetSecurityDescriptorOwner.restype = wintypes.BOOL
        advapi32.GetSecurityDescriptorOwner.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.BOOL),
        ]
        if not advapi32.GetSecurityDescriptorOwner(descriptor, ctypes.byref(owner), ctypes.byref(owner_defaulted)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not owner.value:
            raise RuntimeError("private security descriptor has no owner")
        yield owner, dacl
    finally:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LocalFree.restype = ctypes.c_void_p
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree(descriptor)


def _set_windows_security_info_handle(handle: int, owner_sid: str, *, inheritable_full: bool) -> None:
    """Apply an owner + protected owner-only DACL to an open object handle.

    This is the handle variant of ``SetNamedSecurityInfoW``: it acts on the
    already-open object, so it cannot be redirected by a concurrent pathname
    replacement. No intermediate parent-inherited DACL is written before this final
    handle-bound call, so a failure is surfaced to the caller rather than leaving a
    broadened intermediate ACL in place.
    """
    with _windows_private_security_parts(owner_sid, inheritable_full=inheritable_full) as (owner, dacl):
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.SetSecurityInfo.restype = wintypes.DWORD
        advapi32.SetSecurityInfo.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        result = advapi32.SetSecurityInfo(
            handle,
            1,  # SE_FILE_OBJECT
            _windows_private_security_information(),
            owner,
            None,
            dacl,
            None,
        )
        if result != 0:
            raise ctypes.WinError(result)


_FILE_DIRECTORY_FILE = 0x00000001
_FILE_OPEN_REPARSE_POINT = 0x00200000
_FILE_OPEN_FOR_BACKUP_INTENT = 0x00004000
_FILE_OPEN_IF = 3
_FILE_ATTRIBUTE_DIRECTORY = 0x00000010
_OBJ_CASE_INSENSITIVE = 0x00000040
_FILE_FULL_DIRECTORY_RESTART_INFO = 0x0F
_FILE_FULL_DIRECTORY_INFO = 0x0E
_ERROR_NO_MORE_FILES = 18


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", wintypes.LPWSTR)]


class _OBJECT_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.ULONG),
        ("RootDirectory", wintypes.HANDLE),
        ("ObjectName", ctypes.POINTER(_UNICODE_STRING)),
        ("Attributes", wintypes.ULONG),
        ("SecurityDescriptor", ctypes.c_void_p),
        ("SecurityQualityOfService", ctypes.c_void_p),
    ]


class _IO_STATUS_BLOCK(ctypes.Structure):
    _fields_ = [("Status", ctypes.c_long), ("Information", ctypes.c_void_p)]


def _windows_unicode_string(name: str) -> tuple[_UNICODE_STRING, ctypes.Array]:
    """Build a ``UNICODE_STRING`` over *name*, sized in bytes (UTF-16 code units).

    ``create_unicode_buffer`` allocates for the UTF-16 representation, so non-BMP
    characters (surrogate pairs) are sized correctly; ``Length`` excludes the
    terminating NUL while ``MaximumLength`` includes it. The caller must keep the
    returned buffer alive for the duration of the Win32 call.
    """
    buf = ctypes.create_unicode_buffer(name)
    us = _UNICODE_STRING()
    us.Buffer = ctypes.cast(buf, wintypes.LPWSTR)
    us.Length = ctypes.sizeof(buf) - ctypes.sizeof(ctypes.c_wchar)
    us.MaximumLength = ctypes.sizeof(buf)
    return us, buf


def _object_attributes(parent_handle: int, name: str) -> tuple[_OBJECT_ATTRIBUTES, ctypes.Array]:
    """Build ``OBJECT_ATTRIBUTES`` for *name* relative to *parent_handle*."""
    us, buf = _windows_unicode_string(name)
    oa = _OBJECT_ATTRIBUTES()
    oa.Length = ctypes.sizeof(_OBJECT_ATTRIBUTES)
    oa.RootDirectory = parent_handle
    oa.ObjectName = ctypes.pointer(us)
    oa.Attributes = _OBJ_CASE_INSENSITIVE
    return oa, buf


def _nt_open_relative(
    parent_handle: int,
    name: str,
    *,
    access: int,
    directory: bool,
    share: int = _WINDOWS_NORMAL_SHARE,
) -> int:
    """Open *name* relative to *parent_handle*, no-follow (never follows a junction)."""
    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
    ntdll.NtOpenFile.restype = ctypes.c_long
    ntdll.NtOpenFile.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD,
        ctypes.POINTER(_OBJECT_ATTRIBUTES),
        ctypes.POINTER(_IO_STATUS_BLOCK),
        wintypes.ULONG,
        wintypes.ULONG,
    ]
    oa, _buf = _object_attributes(parent_handle, name)
    io = _IO_STATUS_BLOCK()
    handle = wintypes.HANDLE()
    options = _FILE_OPEN_REPARSE_POINT | _FILE_OPEN_FOR_BACKUP_INTENT | (_FILE_DIRECTORY_FILE if directory else 0)
    status = ntdll.NtOpenFile(
        ctypes.byref(handle),
        access,
        ctypes.byref(oa),
        ctypes.byref(io),
        share,
        options,
    )
    if status != 0:
        raise ctypes.WinError(_ntstatus_to_dos(status))
    return handle.value


def _nt_create_dir_relative(
    parent_handle: int,
    name: str,
    *,
    access: int,
    share: int = _WINDOWS_NORMAL_SHARE,
) -> int:
    """Create *name* as a directory relative to *parent_handle* and open it."""
    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
    ntdll.NtCreateFile.restype = ctypes.c_long
    ntdll.NtCreateFile.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD,
        ctypes.POINTER(_OBJECT_ATTRIBUTES),
        ctypes.POINTER(_IO_STATUS_BLOCK),
        ctypes.c_void_p,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
    ]
    oa, _buf = _object_attributes(parent_handle, name)
    io = _IO_STATUS_BLOCK()
    handle = wintypes.HANDLE()
    options = _FILE_DIRECTORY_FILE | _FILE_OPEN_REPARSE_POINT | _FILE_OPEN_FOR_BACKUP_INTENT
    status = ntdll.NtCreateFile(
        ctypes.byref(handle),
        access,
        ctypes.byref(oa),
        ctypes.byref(io),
        None,
        _FILE_ATTRIBUTE_DIRECTORY,
        share,
        _FILE_OPEN_IF,
        options,
        None,
        0,
    )
    if status != 0:
        raise ctypes.WinError(_ntstatus_to_dos(status))
    return handle.value


def _ntstatus_to_dos(status: int) -> int:
    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
    ntdll.RtlNtStatusToDosError.restype = wintypes.ULONG
    ntdll.RtlNtStatusToDosError.argtypes = [ctypes.c_long]
    return ntdll.RtlNtStatusToDosError(status)


def _enumerate_directory_handle(handle: int) -> Iterator[str]:
    """Yield entry names directly from a directory handle (no pathname re-resolution)."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    info_class = _FILE_FULL_DIRECTORY_RESTART_INFO
    buffer = ctypes.create_string_buffer(65536)
    while True:
        ok = kernel32.GetFileInformationByHandleEx(handle, info_class, ctypes.byref(buffer), ctypes.sizeof(buffer))
        if not ok:
            err = ctypes.get_last_error()
            if err == _ERROR_NO_MORE_FILES:
                return
            raise ctypes.WinError(err)
        info_class = _FILE_FULL_DIRECTORY_INFO
        data = buffer.raw
        offset = 0
        while True:
            (next_offset,) = struct.unpack_from("<I", data, offset)
            (name_len,) = struct.unpack_from("<I", data, offset + 60)
            name = data[offset + 68 : offset + 68 + name_len].decode("utf-16-le")
            if name not in (".", ".."):
                yield name
            if next_offset == 0:
                break
            offset += next_offset


class _WindowsTreeHandle:
    """A no-follow handle to one credential-tree object.

    Attribute inspection, the security update, enumeration, and child open/create
    all operate through this single handle. Children are opened/created *relative*
    to this handle (``RootDirectory``) rather than by re-resolving a pathname, so
    a pathname swap cannot redirect validation, the ACL update, or traversal.
    """

    def __init__(self, path: Path, handle: int, info: _WindowsFileInfo) -> None:
        self.path = path
        self._handle = handle
        self.info = info

    def set_security(self, owner_sid: str, *, inheritable_full: bool) -> None:
        _set_windows_security_info_handle(self._handle, owner_sid, inheritable_full=inheritable_full)

    def enumerate(self) -> Iterator[str]:
        yield from _enumerate_directory_handle(self._handle)

    def open_child(self, name: str) -> _WindowsTreeHandle:
        handle = _nt_open_relative(
            self._handle,
            name,
            access=_WINDOWS_HARDEN_ACCESS,
            directory=False,
            share=_WINDOWS_EXCLUSIVE_SHARE,
        )
        return _wrap_windows_handle(self.path / name, handle)

    def open_or_create_child_dir(self, name: str) -> _WindowsTreeHandle:
        """Open (or create) a child directory relative to this handle, exclusively."""
        try:
            handle = _nt_open_relative(
                self._handle,
                name,
                access=_WINDOWS_HARDEN_ACCESS,
                directory=True,
                share=_WINDOWS_EXCLUSIVE_SHARE,
            )
        except FileNotFoundError:
            handle = _nt_create_dir_relative(
                self._handle,
                name,
                access=_WINDOWS_HARDEN_ACCESS,
                share=_WINDOWS_EXCLUSIVE_SHARE,
            )
        return _wrap_windows_handle(self.path / name, handle)

    def close(self) -> None:
        _close_windows_handle(self._handle)

    def __enter__(self) -> _WindowsTreeHandle:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _wrap_windows_handle(
    path: Path,
    handle: int,
    *,
    reject_reparse: bool = True,
    full_path: Path | None = None,
) -> _WindowsTreeHandle:
    """Read handle info, reject a reparse point, and wrap the handle (closing on error)."""
    try:
        info = _windows_file_info_from_handle(handle)
        target = full_path or path
        if reject_reparse and info.reparse:
            raise ValueError(f"Lark CLI credential path must not be a reparse point: {target}")
        return _WindowsTreeHandle(target, handle, info)
    except BaseException:
        _close_windows_handle(handle)
        raise


def _open_windows_pinned(
    path: Path,
    *,
    access: int,
    reject_reparse: bool = True,
    share: int = _WINDOWS_NORMAL_SHARE,
) -> _WindowsTreeHandle:
    """Open *path* by name, no-follow and pin it (used only for the trusted base)."""
    handle = _create_windows_handle_no_follow(path, access=access, share=share)
    return _wrap_windows_handle(path, handle, reject_reparse=reject_reparse)


def _open_or_create_dir_relative(
    parent: _WindowsTreeHandle,
    name: str,
    *,
    full_path: Path,
    access: int,
    share: int = _WINDOWS_NORMAL_SHARE,
) -> _WindowsTreeHandle:
    """Open a child directory relative to *parent*, creating it if absent."""
    try:
        handle = _nt_open_relative(parent._handle, name, access=access, directory=True, share=share)
    except FileNotFoundError:
        handle = _nt_create_dir_relative(parent._handle, name, access=access, share=share)
    return _wrap_windows_handle(full_path, handle)


def _required_credential_child_dirs(path: Path, root: Path) -> tuple[str, ...]:
    """Return the required sub-directories to ensure beneath *path* before enumerating."""
    if path == root:
        return ("config", "data")
    if path == root / "config":
        return ("locks",)
    return ()


class _WindowsWalkFrame:
    """One active directory frame in the iterative hardening walk.

    An ancestor frame keeps its exclusive directory handle open while deeper frames process
    descendants, which preserves the object-identity/exclusive-share invariant without
    Python recursion (an unbounded tree depth).
    """

    __slots__ = ("path", "handle", "iterator", "close_when_done")

    def __init__(self, path: Path, handle: _WindowsTreeHandle, *, close_when_done: bool) -> None:
        self.path = path
        self.handle = handle
        self.iterator = None
        self.close_when_done = close_when_done


def _walk_and_harden_windows_handle(root_path: Path, root_handle: _WindowsTreeHandle, owner_sid: str, root: Path) -> None:
    """Iteratively validate + harden a credential-tree object using handle-relative traversal.

    A file is only hardened if it has exactly one link: an NTFS hard link shares the
    underlying file object, so changing its security descriptor would also change the
    owner/DACL of every other hard-link path. Directories are opened exclusively (share=0):
    ``SetSecurityInfo`` therefore does not propagate the final inheritable OI|CI ACE into
    as-yet-unvalidated children, and the namespace is locked while it is enumerated. This is a
    plain DFS over a stack rather than recursion, so an unbounded tree depth cannot hit the
    Python recursion limit.
    """
    stack: list[_WindowsWalkFrame] = [_WindowsWalkFrame(root_path, root_handle, close_when_done=False)]
    try:
        while stack:
            frame = stack[-1]
            if frame.iterator is None:
                info = frame.handle.info
                if info.reparse:
                    raise ValueError(f"Lark CLI credential path must not be a reparse point: {frame.path}")
                if not info.is_dir:
                    if info.link_count != 1:
                        raise ValueError(f"Lark CLI credential file must not be hard-linked: {frame.path}")
                    frame.handle.set_security(owner_sid, inheritable_full=False)
                    stack.pop()
                    if frame.close_when_done:
                        frame.handle.close()
                    continue
                frame.handle.set_security(owner_sid, inheritable_full=True)
                for name in _required_credential_child_dirs(frame.path, root):
                    with frame.handle.open_or_create_child_dir(name):
                        pass
                frame.iterator = frame.handle.enumerate()
            try:
                name = next(frame.iterator)
            except StopIteration:
                stack.pop()
                if frame.close_when_done:
                    frame.handle.close()
                continue
            child = frame.handle.open_child(name)
            stack.append(_WindowsWalkFrame(frame.path / name, child, close_when_done=True))
    except BaseException:
        # A hard-linked/reparse descendant raises mid-walk; close every open child frame's
        # handle so nothing leaks (the caller owns the root handle and closes it separately).
        for frame in reversed(stack):
            if frame.close_when_done:
                frame.handle.close()
        raise


def _credential_chain_paths(base_dir: Path, root: Path) -> list[Path]:
    """Return the ancestor chain from *base_dir* down to and including *root*."""
    chain = [base_dir]
    current = base_dir
    for part in root.relative_to(base_dir).parts:
        current = current / part
        chain.append(current)
    return chain


def _set_windows_private_inheritable_directory_dacl(path: Path, owner_sid: str) -> None:
    """Make *path* an owner-only inheritable directory boundary (Windows).

    Uses ``SetNamedSecurityInfoW`` with an ``O:<owner>D:P(A;OICI;FA;;;<owner>)``
    descriptor so ownership is transferred and the OI|CI owner Full Access ACE is
    inheritable by children created afterwards. Legal only on an empty directory;
    see ``_establish_private_directory_boundary``.
    """
    with _windows_private_security_parts(owner_sid, inheritable_full=True) as (owner, dacl):
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
        advapi32.SetNamedSecurityInfoW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        result = advapi32.SetNamedSecurityInfoW(
            str(path),
            1,  # SE_FILE_OBJECT
            _windows_private_security_information(),
            owner,
            None,
            dacl,
            None,
        )
        if result != 0:
            raise ctypes.WinError(result)


def _establish_private_directory_boundary(path: Path) -> None:
    """Make *path* an owner-only inheritable directory boundary.

    Only legal while *path* is an empty directory, so the OI|CI owner ACE can
    propagate to objects created underneath afterwards. Windows uses
    ``SetNamedSecurityInfoW``; POSIX uses ``chmod 0o700``.
    """
    if _credential_tree_path_kind(path) != "dir":
        raise ValueError(f"Lark CLI private boundary must be a directory: {path}")
    if next(path.iterdir(), None) is not None:
        raise ValueError("Lark CLI private directory boundary must be established while empty")
    if os.name == "nt":
        _set_windows_private_inheritable_directory_dacl(path, _resolve_current_user_sid())
    else:
        path.chmod(0o700)


def _mkdir_under_private_boundary(path: Path) -> None:
    """Create a child directory beneath an already-private boundary.

    On Windows, do not pass ``mode=0o700``: Python 3.12.4+ synthesizes its own
    Windows ACL for that mode, replacing the owner-only ACL inherited from the
    private parent. A plain ``mkdir()`` lets the child inherit the parent's
    inheritable owner-only ACE.
    """
    if os.name == "nt":
        path.mkdir()
    else:
        path.mkdir(mode=0o700)


def lark_cli_managed_gateway_dir() -> Path:
    """Gateway-scoped DeerFlow-managed lark-cli install root."""
    return get_paths().base_dir / "integrations" / INTEGRATION_ID / "gateway-cli"


def lark_cli_managed_sandbox_dir() -> Path:
    """Gateway-visible source directory mounted into Linux AIO sandboxes."""
    return get_paths().base_dir / "integrations" / INTEGRATION_ID / "sandbox-cli"


def _lark_cli_release_asset_name(version: str, arch: str) -> str:
    tag = _normalize_lark_cli_version_tag(version)
    if tag is None:
        raise ValueError(f"Invalid Lark CLI version tag: {version!r}")
    if arch not in LARK_CLI_LINUX_ARCHES:
        raise ValueError(f"Unsupported Lark CLI Linux architecture: {arch!r}")
    return f"lark-cli-{tag.removeprefix('v')}-linux-{arch}.tar.gz"


def _lark_cli_release_asset_url(version: str, asset_name: str) -> str:
    tag = _normalize_lark_cli_version_tag(version)
    if tag is None:
        raise ValueError(f"Invalid Lark CLI version tag: {version!r}")
    quoted_asset = urllib.parse.quote(asset_name, safe="")
    return f"https://github.com/{LARK_CLI_GITHUB_REPO}/releases/download/{tag}/{quoted_asset}"


def _download_lark_release_asset(version: str, asset_name: str, *, max_bytes: int = LARK_CLI_MAX_RUNTIME_ASSET_BYTES) -> bytes:
    """Download one official release asset with a strict size bound."""
    request = urllib.request.Request(
        _lark_cli_release_asset_url(version, asset_name),
        headers={"Accept": "application/octet-stream", "User-Agent": "deer-flow"},
    )
    try:
        with urllib.request.urlopen(request, timeout=LARK_CLI_DOWNLOAD_TIMEOUT_SECONDS) as response:
            chunks: list[bytes] = []
            total = 0
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"Lark CLI release asset {asset_name!r} is too large.")
                chunks.append(chunk)
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - network boundary
        raise ValueError(f"Could not download official Lark CLI release asset {asset_name!r} for {version}.") from exc
    return b"".join(chunks)


def _release_checksums(raw: bytes) -> dict[str, str]:
    checksums: dict[str, str] = {}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Lark CLI release checksums are not valid UTF-8.") from exc
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) < 2 or not re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            continue
        checksums[parts[-1].lstrip("*")] = parts[0].lower()
    return checksums


def _extract_lark_cli_runtime_binary(archive: bytes, destination: Path) -> None:
    """Safely extract the single CLI executable from an official tar archive."""
    candidate: bytes | None = None
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tf:
            for member in tf.getmembers():
                normalized = posixpath.normpath(member.name.replace("\\", "/"))
                parts = PurePosixPath(normalized).parts
                if normalized.startswith("/") or ".." in parts or member.issym() or member.islnk() or not (member.isdir() or member.isfile()):
                    raise ValueError(f"Unsafe Lark CLI runtime archive member: {member.name}")
                if member.isfile():
                    total += member.size
                    if total > LARK_CLI_MAX_RUNTIME_ASSET_BYTES:
                        raise ValueError("Lark CLI runtime archive expands beyond the allowed size.")
                    if PurePosixPath(normalized).name == "lark-cli":
                        extracted = tf.extractfile(member)
                        if extracted is None or candidate is not None:
                            raise ValueError("Lark CLI runtime archive must contain exactly one lark-cli executable.")
                        candidate = extracted.read()
    except tarfile.TarError as exc:
        raise ValueError("Lark CLI runtime archive is not a valid tar archive.") from exc
    if not candidate:
        raise ValueError("Lark CLI runtime archive does not contain a lark-cli executable.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    _publish_bytes_atomically(destination, candidate)
    destination.chmod(0o755)


def _publish_bytes_atomically(path: Path, content: bytes) -> None:
    """Publish *content* at *path* without exposing a partial file.

    Flush and fsync a same-directory temporary file before ``os.replace``.
    Callers own the final mode: runtime binaries and launchers use 0o755;
    staged skill files and manifests become read-only through
    ``make_skill_tree_sandbox_readable``. The parent directory is not fsynced,
    so this helper alone does not guarantee publication survives power loss.
    A failed write, fsync, or replace leaves the previous file intact.
    Removing the temporary is best-effort and must not replace that error.
    """
    fd, temporary_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(temporary_name)
    try:
        handle = os.fdopen(fd, "wb")
        fd = None  # The file object now owns the descriptor.
        with handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        cleanup_failed_atomic_write(temporary, fd)
        raise


def _write_lark_cli_sandbox_launcher(staging: Path) -> None:
    launcher = staging / "bin" / "lark-cli"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    _publish_bytes_atomically(launcher, LARK_CLI_SANDBOX_LAUNCHER_SCRIPT.encode("utf-8"))
    launcher.chmod(0o755)


def _runtime_artifact_is_executable(relative: Path, candidate: Path) -> bool:
    """Decide whether a managed runtime artifact is executable, platform-aware.

    POSIX keeps the strict executable-bit contract. NTFS cannot represent the
    exec bit, so Windows validates these Linux-only artifacts by content
    instead: the per-arch binaries must carry an executable image magic and
    the ``bin/lark-cli`` launcher must be a script with a shebang.
    """
    if os.name != "nt":
        return candidate.stat().st_mode & 0o111 != 0
    with candidate.open("rb") as handle:
        prefix = handle.read(EXEC_SNIFF_BYTES)
    if relative == Path("bin/lark-cli"):
        return prefix.startswith(b"#!")
    return is_executable_binary_prefix(prefix)


def _validate_runtime_tree(root: Path) -> None:
    if root.is_symlink() or root.is_junction() or not root.is_dir():
        raise ValueError("Managed Lark CLI sandbox runtime root must be a regular directory without a symlink or junction.")
    for path in root.rglob("*"):
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"Managed Lark CLI sandbox runtime must not contain a symlink or junction: {path}")
        if not (path.is_dir() or path.is_file()):
            raise ValueError(f"Managed Lark CLI sandbox runtime contains an unsupported file type: {path}")


def _validate_lark_cli_sandbox_runtime(root: Path) -> None:
    _validate_runtime_tree(root)
    for relative in (Path("bin/lark-cli"), *(Path(f"linux-{arch}/lark-cli") for arch in LARK_CLI_LINUX_ARCHES)):
        candidate = root / relative
        if not candidate.is_file():
            raise ValueError(f"Managed Lark CLI sandbox runtime is missing a regular file: {relative}")
        if not _runtime_artifact_is_executable(relative, candidate):
            raise ValueError(f"Managed Lark CLI sandbox runtime file is not executable: {relative}")


def _read_json_object_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


@contextmanager
def _exclusive_install_lock(lock_path: Path, thread_lock):
    """Hold one advisory file lock plus its in-process counterpart."""
    with thread_lock, lock_path.open("a+b") as lock_file:
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()
        lock_file.seek(0)
        if fcntl is not None:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
        else:  # pragma: no cover - Windows fallback

            def acquire_region() -> None:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)

            retry_until_locked(
                acquire_region,
                deadline=time.monotonic() + _INSTALL_LOCK_TIMEOUT_SECONDS,
                sleep=time.sleep,
                monotonic=time.monotonic,
                timeout_message="Lark install lock timed out",
            )
        try:
            yield
        finally:
            lock_file.seek(0)
            if fcntl is not None:
                fcntl.flock(lock_file, fcntl.LOCK_UN)
            else:  # pragma: no cover - Windows fallback
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)


def _lark_credential_thread_lock(user_id: str) -> threading.Lock:
    with _LARK_CREDENTIAL_LOCKS_GUARD:
        return _LARK_CREDENTIAL_LOCKS.setdefault(user_id, threading.Lock())


def _lark_hardening_thread_lock(user_id: str) -> threading.RLock:
    """Per-user lock that serializes credential-tree hardening across threads.

    Distinct from :func:`_lark_credential_thread_lock`, which callers may already
    hold (and which is non-reentrant); reusing it inside ``ensure`` would self-deadlock.
    """
    with _LARK_HARDENING_LOCKS_GUARD:
        return _LARK_HARDENING_LOCKS.setdefault(user_id, threading.RLock())


@contextmanager
def _lark_hardening_lock(user_id: str, paths: Paths):
    """Serialize credential-tree hardening across threads and Gateway worker processes.

    The advisory lock file lives directly under the trusted ``paths.base_dir`` anchor, not
    under the per-user chain — that chain is only validated by the handle-relative walker
    *after* this lock is taken, so placing the lock file beneath an unverified ancestor would
    itself be a pathname write before reparse validation. It is a separate lock domain from
    the non-reentrant ``_lark_credential_lock`` so ``credential lock -> ensure -> hardening
    lock`` never self-deadlocks, and the advisory file lock covers ``GATEWAY_WORKERS`` > 1.
    """
    user_dir = paths.user_dir(user_id)  # validates user_id
    paths.base_dir.mkdir(parents=True, exist_ok=True)
    lock_path = paths.base_dir / f".{INTEGRATION_ID}.{user_dir.name}.hardening.lock"
    with _exclusive_install_lock(lock_path, _lark_hardening_thread_lock(user_id)):
        yield


@contextmanager
def _lark_credential_lock(user_id: str):
    """Serialize credential replacement for one user across threads/processes.

    On Windows the advisory lock file is anchored directly under the trusted
    ``paths.base_dir`` (mirroring :func:`_lark_hardening_lock`), because the per-user
    chain is only validated by the handle-relative walker *after* this lock is taken —
    writing a lock file beneath an unverified ancestor (e.g. a junction at
    ``integrations``) would itself be a pathname write before reparse validation. POSIX
    keeps the original location under the per-user ``integrations`` directory.
    """
    paths = get_paths()
    user_dir = paths.user_dir(user_id)  # validates user_id
    if os.name == "nt":
        paths.base_dir.mkdir(parents=True, exist_ok=True)
        lock_path = paths.base_dir / f".{INTEGRATION_ID}.{user_dir.name}.credentials.lock"
    else:
        root = user_dir / "integrations" / INTEGRATION_ID
        root.parent.mkdir(parents=True, exist_ok=True)
        lock_path = root.parent / f".{INTEGRATION_ID}.credentials.lock"
    with _exclusive_install_lock(lock_path, _lark_credential_thread_lock(user_id)):
        yield


def _lark_flow_state_path(user_id: str) -> Path:
    return _lark_cli_credential_root(user_id) / LARK_CLI_FLOW_STATE_FILE


def _write_json_file_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    os.close(fd)
    temp_path = Path(temp_name)
    try:
        temp_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        temp_path.chmod(0o600)
        os.replace(temp_path, path)
    finally:
        cleanup_failed_atomic_write(temp_path)


_LARK_FLOW_DEVICE_CODE_UNSET: Any = object()


def _write_lark_flow_generation_locked(user_id: str, generation: str, *, device_code: Any = _LARK_FLOW_DEVICE_CODE_UNSET) -> None:
    ensure_lark_cli_credential_tree(user_id)
    state: dict[str, Any] = {"generation": generation}
    if device_code is not _LARK_FLOW_DEVICE_CODE_UNSET:
        # Only the digest is persisted; the single-use bearer code itself
        # stays in memory.
        state["device_code_digest"] = _lark_login_code_digest(device_code)
    _write_json_file_atomic(_lark_flow_state_path(user_id), state)


def _advance_lark_flow_generation_locked(user_id: str) -> str:
    generation = uuid4().hex
    _write_lark_flow_generation_locked(user_id, generation)
    # A new flow supersedes every in-flight login run for this user: the
    # orphaned process would otherwise keep polling a device code the caller
    # can no longer complete.
    _abandon_lark_login_runs(user_id)
    return generation


def _require_lark_flow_generation_locked(user_id: str, generation: str) -> str:
    expected = generation.strip()
    state = _read_json_object_file(_lark_flow_state_path(user_id))
    if not expected or state is None or state.get("generation") != expected:
        raise LarkFlowSupersededError("This Lark integration flow was superseded by a newer action.")
    return expected


def _require_current_lark_device_code_locked(user_id: str, device_code: str) -> None:
    """Reject a poll for a device code the flow has already replaced (caller holds the credential lock).

    ``start_lark_auth`` records the digest of the issued code in the flow state
    on mint success, so a delayed poll for a stale code fails here instead of
    claiming the flow's single login slot and blocking polls for the current
    code. A failed reissue mint leaves the previous code's digest in place —
    the previous flow stays attachable, matching the pre-fence behavior.
    """
    state = _read_json_object_file(_lark_flow_state_path(user_id))
    if state is not None and "device_code_digest" in state and state["device_code_digest"] != _lark_login_code_digest(device_code):
        raise ValueError("This device_code is no longer the current Lark authorization code. Restart the authorization flow.")


class _RuntimeModes:
    """Keep managed directories writable through publication, rollback and cleanup.

    A directory can move between staging, the mount and a backup, so each one
    is pinned by inode and restored even when its original name was reused.
    """

    def __init__(self) -> None:
        self._pinned: dict[tuple[int, int], tuple[int, int]] = {}

    def allow_writes(self, root: Path) -> None:
        if os.name != "posix":
            return
        for _, _, _, fd in os.fwalk(root, follow_symlinks=False):
            info = os.fstat(fd)
            key = (info.st_dev, info.st_ino)
            mode = stat.S_IMODE(info.st_mode)
            if key in self._pinned or mode & stat.S_IWUSR:
                continue
            pinned = os.dup(fd)
            try:
                os.fchmod(pinned, mode | stat.S_IWUSR)
            except BaseException:
                os.close(pinned)
                raise
            self._pinned[key] = (pinned, mode)

    def reopen(self) -> None:
        """Make every pinned directory writable again before unwinding."""
        for pinned, mode in self._pinned.values():
            with suppress(OSError):
                os.fchmod(pinned, mode | stat.S_IWUSR)

    def restore(self, root: Path) -> None:
        """Restore directories that are live under ``root``.

        Directories left in staging or a backup stay writable until cleanup
        removes them. Every restore is attempted before the first error is raised.
        """
        if os.name != "posix" or not self._pinned:
            return
        live = {(info.st_dev, info.st_ino) for info in (os.fstat(fd) for _, _, _, fd in os.fwalk(root, follow_symlinks=False))}
        failure: OSError | None = None
        for key, (pinned, mode) in self._pinned.items():
            if key not in live:
                continue
            try:
                os.fchmod(pinned, mode)
            except OSError as exc:
                failure = failure or exc
        if failure is not None:
            raise failure

    def close(self) -> None:
        for pinned, _ in self._pinned.values():
            with suppress(OSError):
                os.close(pinned)
        self._pinned.clear()


def _remove_empty_runtime_backup(backup: Path) -> None:
    # Preserve the original error and any files that failed to roll back.
    with suppress(OSError):
        backup.rmdir()


def _replace_runtime_file(source: Path, target: Path, saved: Path) -> None:
    # Keep the executable reachable while preparing its rollback copy.
    try:
        try:
            os.link(target, saved)
        except OSError:
            shutil.copy2(target, saved)
        os.replace(source, target)
    except BaseException:
        cleanup_failed_atomic_write(saved)
        raise


def _publish_runtime_tree(staged: Path, live: Path, backup: Path, rollback: ExitStack) -> None:
    """Keep the Docker bind mount and shared directories in place."""
    marker = staged / LARK_CLI_RUNTIME_MANIFEST_FILE
    retired: list[tuple[Path, Path]] = []

    def publish(source: Path, target: Path, saved: Path) -> None:
        if source.is_dir() and target.is_dir():
            saved.mkdir(mode=0o700)
            rollback.callback(_remove_empty_runtime_backup, saved)
            retired.extend((p, saved / p.name) for p in target.iterdir() if not (source / p.name).exists())
            for child in sorted(source.iterdir(), key=lambda p: (p.name in ("bin", "lark-cli"), p.name)):
                if child != marker:
                    publish(child, target / child.name, saved / child.name)
        elif source.is_file() and target.is_file():
            _replace_runtime_file(source, target, saved)
            rollback.callback(os.replace, saved, target)
        else:
            if target.exists():
                target.rename(saved)
                rollback.callback(saved.rename, target)
            source.rename(target)
            rollback.callback(target.rename, source)

    # An offline launcher can rely on helpers in other directories. Retire
    # them only after the new launcher is in place, before the version marker.
    publish(staged, live, backup)
    for target, saved in retired:
        target.rename(saved)
        rollback.callback(saved.rename, target)
    publish(marker, live / marker.name, backup / marker.name)


class _LarkUpdate:
    """Keep all candidates private until the whole install has been validated."""

    def __init__(self, cleanup: ExitStack) -> None:
        self.cleanup = cleanup
        self.staged: dict[Path, Path] = {}
        # Registered before stage cleanup, so its descriptors outlive disposal.
        self.runtime_modes = _RuntimeModes()
        cleanup.callback(self.runtime_modes.close)
        self.runtime_root_mode = 0o700

    def stage(self, target: Path) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        candidate = Path(tempfile.mkdtemp(prefix=f".installing-{target.name}-", dir=target.parent))
        self.cleanup.callback(shutil.rmtree, candidate, ignore_errors=True)
        self.staged[target] = candidate
        return candidate

    def publish(self) -> None:
        # Publish skills last. Each rename stays on its target's filesystem.
        # Record the inverse of each completed move, including first installs.
        # Leave any unrecoverable backup intact if restoring it also fails.
        backups = []
        skills = lark_integration_root()
        runtime = lark_cli_managed_sandbox_dir()
        try:
            with ExitStack() as rollback:
                try:
                    for target in sorted(self.staged, key=lambda path: path == skills):
                        candidate = self.staged[target]
                        backup = target.with_name(f".replacing-{target.name}-{uuid4().hex}")
                        if target == runtime:
                            # A sandbox can pin this directory even during first install.
                            # Roll back the files, but keep the mount point for a retry.
                            target.mkdir(mode=self.runtime_root_mode, exist_ok=True)
                            _validate_runtime_tree(target)
                            self.runtime_modes.allow_writes(target)
                            _publish_runtime_tree(candidate, target, backup, rollback)
                            backups.append(backup)
                            continue
                        if target.exists():
                            backups.append(backup)
                            target.rename(backup)
                            rollback.callback(backup.rename, target)
                        candidate.rename(target)
                        rollback.callback(target.rename, candidate)
                    # Restore live modes while every move can still be undone.
                    if runtime in self.staged:
                        self.runtime_modes.restore(runtime)
                except BaseException:
                    # A partial restore can leave directories read-only again.
                    self.runtime_modes.reopen()
                    raise
                rollback.pop_all()
        except BaseException as exc:
            if runtime in self.staged:
                # Rollback reopened the previous release; restore its modes again.
                try:
                    self.runtime_modes.restore(runtime)
                except OSError as restore_error:
                    exc.add_note(f"Restoring Lark CLI runtime directory modes after rollback also failed: {restore_error}")
            raise
        for backup in backups:
            shutil.rmtree(backup, ignore_errors=True)


@contextmanager
def _lark_update() -> Iterator[_LarkUpdate]:
    """Serialize installers across users, threads and Gateway workers."""
    parent = get_paths().integration_skills_dir()
    parent.mkdir(parents=True, exist_ok=True)
    with _exclusive_install_lock(parent / ".lark-cli.install.lock", _LARK_INSTALL_THREAD_LOCK), ExitStack() as cleanup:
        update = _LarkUpdate(cleanup)
        yield update
        update.publish()


def _ensure_managed_sandbox_lark_cli(version: str, update: _LarkUpdate) -> Path:
    """Prepare verified official Linux binaries for AIO sandbox execution."""
    tag = _normalize_lark_cli_version_tag(version)
    if tag is None:
        raise ValueError(f"Invalid Lark CLI version tag: {version!r}")
    target = lark_cli_managed_sandbox_dir()
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    update.cleanup.enter_context(_exclusive_install_lock(parent / ".sandbox-cli.install.lock", _LARK_RUNTIME_INSTALL_THREAD_LOCK))
    manifest = _read_json_object_file(target / LARK_CLI_RUNTIME_MANIFEST_FILE)
    if manifest and manifest.get("version") == tag:
        _validate_lark_cli_sandbox_runtime(target)
        return target

    staging = update.stage(target)
    source_override = os.getenv(LARK_CLI_SANDBOX_RUNTIME_SOURCE_ENV)
    if source_override:
        source = Path(source_override)
        _validate_lark_cli_sandbox_runtime(source)
        update.runtime_root_mode = source.stat().st_mode & 0o777
        try:
            shutil.copytree(source, staging, dirs_exist_ok=True, symlinks=False)
        finally:
            # copytree preserves directory permissions, even on a partial copy.
            update.runtime_modes.allow_writes(staging)
    else:
        checksums = _release_checksums(_download_lark_release_asset(tag, "checksums.txt", max_bytes=1024 * 1024))
        for arch in LARK_CLI_LINUX_ARCHES:
            asset_name = _lark_cli_release_asset_name(tag, arch)
            archive = _download_lark_release_asset(tag, asset_name)
            expected = checksums.get(asset_name)
            actual = hashlib.sha256(archive).hexdigest()
            if expected is None or actual != expected:
                raise ValueError(f"Lark CLI release asset checksum mismatch: {asset_name}")
            _extract_lark_cli_runtime_binary(archive, staging / f"linux-{arch}" / "lark-cli")
        _write_lark_cli_sandbox_launcher(staging)

    _validate_lark_cli_sandbox_runtime(staging)
    marker = staging / LARK_CLI_RUNTIME_MANIFEST_FILE
    marker.unlink(missing_ok=True)
    marker.write_text(json.dumps({"version": tag}, indent=2) + "\n", encoding="utf-8")
    return target


def _lark_cli_managed_bin_dir() -> Path:
    return lark_cli_managed_gateway_dir() / "node_modules" / ".bin"


def _lark_cli_managed_path(install_root: Path | None = None) -> str | None:
    bin_dir = install_root / "node_modules" / ".bin" if install_root is not None else _lark_cli_managed_bin_dir()
    for name in ("lark-cli", "lark-cli.cmd"):
        candidate = bin_dir / name
        if candidate.exists():
            return str(candidate)
    return None


def lark_cli_env_overlay(user_id: str, *, sandbox_paths: bool = False, broker: bool = False) -> dict[str, str]:
    """Environment overlay for lark-cli using DeerFlow-managed credentials.

    The directories are per-user so a local trusted-mode login cannot bleed across
    accounts.

    When ``broker`` is set (Pattern B, issue #4338), the sandbox talks to a broker
    sidecar that owns the credentials, so the overlay carries only the broker URL
    and the runtime PATH — never ``LARKSUITE_CLI_CONFIG_DIR`` / ``DATA_DIR``. This
    keeps the plaintext app secret / OAuth tokens out of the sandbox filesystem
    entirely. ``broker`` implies ``sandbox_paths``.
    """
    if broker:
        return {
            "PATH": f"{LARK_CLI_SANDBOX_RUNTIME_DIR}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            LARK_BROKER_URL_ENV: LARK_BROKER_SANDBOX_URL,
        }
    if sandbox_paths:
        config_dir: Path | str = LARK_CLI_SANDBOX_CONFIG_DIR
        data_dir: Path | str = LARK_CLI_SANDBOX_DATA_DIR
    else:
        config_dir = lark_cli_config_dir(user_id)
        data_dir = lark_cli_data_dir(user_id)
        ensure_lark_cli_credential_tree(user_id)
    overlay = {
        "LARKSUITE_CLI_CONFIG_DIR": str(config_dir),
        "LARKSUITE_CLI_DATA_DIR": str(data_dir),
        "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1",
        "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1",
    }
    if not sandbox_paths and _lark_cli_managed_path() is not None:
        overlay["PATH"] = f"{_lark_cli_managed_bin_dir()}{os.pathsep}{os.environ.get('PATH', '')}"
    elif sandbox_paths:
        overlay["PATH"] = f"{LARK_CLI_SANDBOX_RUNTIME_DIR}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    return overlay


def lark_cli_env(user_id: str) -> dict[str, str]:
    """Full environment for Gateway-side lark-cli probes."""
    return {**os.environ, **lark_cli_env_overlay(user_id)}


def probe_lark_cli() -> LarkCliProbe:
    path = _resolve_lark_cli_path()
    if path is None:
        return LarkCliProbe(available=False, error="lark-cli is not installed on the Gateway")
    return _probe_lark_cli_at_path(path)


def _probe_lark_cli_at_path(path: str) -> LarkCliProbe:
    try:
        result = subprocess.run(
            [path, "--version"],
            check=False,
            capture_output=True,
            text=True,
            encoding=LARK_CLI_SUBPROCESS_ENCODING,
            errors="replace",
            timeout=5,
        )
    except Exception as exc:  # noqa: BLE001 - probe boundary
        return LarkCliProbe(available=False, path=path, error=str(exc))

    output = (result.stdout or result.stderr or "").strip()
    if result.returncode != 0:
        return LarkCliProbe(available=False, path=path, error=output or f"exit code {result.returncode}")
    return LarkCliProbe(available=True, path=path, version=output or None)


def probe_lark_auth(user_id: str, *, verify: bool = False) -> LarkAuthProbe:
    """Probe the user's Lark authorization state.

    By default this only checks local token presence (``auth status --json``),
    which is cheap and offline — suitable for the frequently-polled status
    endpoint. Pass ``verify=True`` to add ``--verify`` for a live token check
    against Lark; reserve that for the explicit "complete authorization" step
    since it costs a network round-trip on every call.
    """
    path = _resolve_lark_cli_path()
    if path is None:
        return LarkAuthProbe(status="unavailable", message="lark-cli is not installed on the Gateway")
    app_config = read_lark_app_config(user_id)
    if not app_config["configured"]:
        return LarkAuthProbe(status="not_configured", message="Lark app is not configured")
    args = [path, "auth", "status", "--json"]
    if verify:
        args.append("--verify")
    try:
        result = subprocess.run(
            args,
            check=False,
            capture_output=True,
            text=True,
            encoding=LARK_CLI_SUBPROCESS_ENCODING,
            errors="replace",
            timeout=8,
            env=lark_cli_env(user_id),
        )
    except subprocess.TimeoutExpired:
        return LarkAuthProbe(status="error", message="lark-cli auth status timed out")
    except Exception as exc:  # noqa: BLE001 - probe boundary
        return LarkAuthProbe(status="error", message=str(exc))

    raw = (result.stdout or result.stderr or "").strip()
    data: dict[str, Any] | None = None
    if raw:
        try:
            parsed = json.loads(raw)
            data = parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            data = None

    if result.returncode != 0:
        message = _auth_error_message(data) if data else raw
        return LarkAuthProbe(status="not_authorized", message=message or "Lark user authorization is not configured")

    user = None
    if data:
        identities = data.get("identities")
        if isinstance(identities, dict):
            user_info = identities.get("user")
            if isinstance(user_info, dict):
                user = str(user_info.get("userName") or user_info.get("openId") or "") or None
        if user is None and data.get("userName"):
            user = str(data["userName"])
    if verify:
        return LarkAuthProbe(
            status="authenticated",
            user=user,
            message="Lark/Feishu authorization is live-verified.",
            verified=True,
        )
    return LarkAuthProbe(
        status="authenticated",
        user=user,
        message="Lark/Feishu credentials are configured locally but not live-verified.",
        verified=False,
    )


def _resolve_sandbox_runtime_readiness(
    config: AppConfig,
    *,
    probe: bool,
) -> tuple[str, bool, str | None, bool]:
    """Resolve the sandbox lark-cli runtime mode and readiness.

    Modes:
    - ``none``: sandboxes don't run lark-cli (non-AIO provider).
    - ``gateway-download``: local AIO — the Gateway stages a ``sandbox-cli`` dir
      and bind-mounts it; ready when that dir validates.
    - ``init-container``: remote provisioner — a lark-cli init image provisions
      the runtime binary + plaintext credential mounts (Pattern A); ready when
      the provisioner reports the init image is configured.
    - ``broker``: remote provisioner — a lark-cli broker sidecar holds the
      credentials and the sandbox gets only a shim (Pattern B, issue #4338);
      ready when the provisioner reports the broker image is configured. Broker
      supersedes ``init-container`` when both are available.

    ``probe`` gates the (best-effort, short-timeout) provisioner capability call.

    The fourth element reports whether readiness was actually evaluated. It is
    False only for the unevaluated remote fallback (``probe=False`` with a
    remote provisioner) and lives next to that branch so the two can never
    drift apart; every other mode resolves readiness deterministically or via
    a real probe, so it reports True.
    """
    mode = _lark_cli_sandbox_runtime_mode(config)
    if mode == "remote_probe":
        if not probe:
            return "init-container", False, None, False
        caps = _probe_provisioner_capabilities(config)
        if caps is None:
            return "init-container", False, "Could not reach the provisioner to confirm the lark-cli runtime image.", True
        # Pattern B (broker) supersedes Pattern A (init-container binary) when
        # the provisioner has a broker image configured.
        if caps["lark_cli_broker_image"]:
            return "broker", True, None, True
        if caps["lark_cli_init_image"]:
            return "init-container", True, None, True
        return "init-container", False, "The provisioner has no lark-cli runtime image configured (LARK_CLI_INIT_IMAGE / LARK_CLI_BROKER_IMAGE).", True

    if mode == "local_mount":
        # Local AIO: Gateway-download runtime dir.
        runtime_dir = lark_cli_managed_sandbox_dir()
        try:
            _validate_lark_cli_sandbox_runtime(runtime_dir)
        except (ValueError, OSError):
            return "gateway-download", False, "The managed sandbox lark-cli runtime is not installed.", True
        return "gateway-download", True, None, True

    # "none" or an unrecognized mode fails closed.
    return "none", False, "Sandbox does not run lark-cli in this configuration.", True


# Machine-readable marker the provisioner attaches to a lark
# provisioning-config conflict (409/503) so the Gateway drops its cached
# broker capability observation. Keep in sync with docker/provisioner/app.py.
PROVISIONER_CAPABILITY_REFRESH_HEADER = "X-DeerFlow-Capability-Refresh"
PROVISIONER_CAPABILITY_REFRESH_LARK_BROKER = "lark-broker"
LARK_BROKER_MODE_TTL_SECONDS = 60
# Negative results (broker not active) are cached longer than positive ones: a
# non-broker remote-provisioner deployment stays non-broker for the life of the
# process far more often than it flips on, so this keeps the hot bash path from
# re-probing every minute. A positive result still refreshes on the shorter TTL.
LARK_BROKER_MODE_NEGATIVE_TTL_SECONDS = 300
# Tight admission probe budget, separate from the Settings status probe (5s).
# Command execution uses the sandbox's attested mode and never probes here.
LARK_BROKER_MODE_PROBE_TIMEOUT_SECONDS = 1.5
LARK_BROKER_MODE_PROBE_RETRY_SECONDS = 1.5
# Only cache/flight bookkeeping holds this lock; HTTP and waiting never do.
_LARK_BROKER_MODE_CACHE_LOCK = threading.Lock()
_LARK_BROKER_MODE_PROBES: dict[tuple[str, str], Future[bool]] = {}


@dataclass(frozen=True)
class _LarkBrokerModeCacheEntry:
    active: bool | None
    confirmed_at: float
    retry_after: float = 0.0


class LarkBrokerCapabilityUnknownError(RuntimeError):
    """The provisioner's broker capability could not be confirmed.

    Raised instead of guessing: only a confirmed observation may select
    credential placement. Callers holding a stronger, Pod-level attestation may
    catch this and defer the deployment-level decision; everything else fails
    closed.
    """


def _known_broker_requirement(active: bool | None) -> bool:
    if active is True:
        return True
    raise LarkBrokerCapabilityUnknownError("Provisioner Lark broker capability is unknown; refusing to mount credentials in the sandbox")


def _fresh_broker_observation(cached: _LarkBrokerModeCacheEntry, now: float, observed_mode: bool | None) -> bool | None:
    """Return the still-trustworthy cached observation, or None when a new probe is required.

    A contradictory ``observed_mode`` never receives the cached value: the
    in-flight or next probe must confirm which mode the provisioner actually runs.
    """
    if now < cached.retry_after:
        return _known_broker_requirement(cached.active)
    ttl = LARK_BROKER_MODE_TTL_SECONDS if cached.active else LARK_BROKER_MODE_NEGATIVE_TTL_SECONDS
    if not cached.retry_after and now - cached.confirmed_at < ttl and (observed_mode is None or observed_mode is cached.active):
        return cached.active
    return None


def sandbox_lark_broker_active(config: AppConfig | None = None, *, observed_mode: bool | None = None) -> bool:
    """Whether sandbox ``lark-cli`` runs in broker mode (Pattern B).

    Only confirmed capabilities may select credential placement. An unavailable
    or malformed response is unknown, never a negative observation. Keep a known
    broker requirement through outages; without one, fail closed. A confirmed
    non-broker observation is likewise only trusted inside its TTL: once it goes
    stale, or while a refresh is backing off after a probe failure, admission
    raises instead of trusting a negative that would mount credentials on a pod
    whose mode is no longer verified. Execution uses the mode reported for the
    actual sandbox, rather than probing again. An attested ``observed_mode``
    contradicting a cached observation forces one shared refresh before
    admission decides whether the Pod needs replacement.
    """
    if config is None:
        from deerflow.config.app_config import get_app_config

        config = get_app_config()

    if _lark_cli_sandbox_runtime_mode(config) != "remote_probe":
        return False

    cache_key = (_sandbox_config_value(config, "provisioner_url").rstrip("/"), _sandbox_config_value(config, "provisioner_api_key"))
    probe_owner = False
    with _LARK_BROKER_MODE_CACHE_LOCK:
        cache = getattr(sandbox_lark_broker_active, "_cache", {})
        sandbox_lark_broker_active._cache = cache  # type: ignore[attr-defined]
        cached = cache.get(cache_key)
        flight = _LARK_BROKER_MODE_PROBES.get(cache_key)
        if flight is None:
            now = time.monotonic()
            if cached is not None:
                fresh = _fresh_broker_observation(cached, now, observed_mode)
                if fresh is not None:
                    return fresh
            flight = Future()
            _LARK_BROKER_MODE_PROBES[cache_key] = flight
            probe_owner = True

    if not probe_owner:
        if cached is not None:
            # A probe another caller started does not invalidate this caller's
            # still-fresh observation; only a contradictory attestation waits.
            fresh = _fresh_broker_observation(cached, time.monotonic(), observed_mode)
            if fresh is not None:
                return fresh
        return flight.result()

    try:
        # One flight per endpoint/auth identity shares success AND failure.
        # It also orders observations without blocking unrelated endpoints.
        caps = _probe_provisioner_capabilities(config, timeout=LARK_BROKER_MODE_PROBE_TIMEOUT_SECONDS)
        active = caps.get("lark_cli_broker_image") if isinstance(caps, dict) else None
        now = time.monotonic()
        if isinstance(active, bool):
            entry = _LarkBrokerModeCacheEntry(active, now)
        else:
            # Backoff is separate from confirmation freshness: failure never
            # authorizes False or extends a previous observation's TTL.
            entry = _LarkBrokerModeCacheEntry(
                cached.active if cached is not None else None,
                cached.confirmed_at if cached is not None else 0.0,
                retry_after=now + LARK_BROKER_MODE_PROBE_RETRY_SECONDS,
            )
        with _LARK_BROKER_MODE_CACHE_LOCK:
            cache[cache_key] = entry
        flight.set_result(active if isinstance(active, bool) else _known_broker_requirement(entry.active))
    except BaseException as exc:
        # Publish every outcome so waiters cannot be stranded by an exception.
        flight.set_exception(exc)
    finally:
        with _LARK_BROKER_MODE_CACHE_LOCK:
            _LARK_BROKER_MODE_PROBES.pop(cache_key, None)
    return flight.result()


def invalidate_cached_lark_broker_mode(provisioner_url: str, api_key: str | None = None) -> None:
    """Drop the cached broker-mode observation for one provisioner identity.

    The provisioner marks a lark provisioning-config conflict (409/503) with
    ``PROVISIONER_CAPABILITY_REFRESH_HEADER`` so a deployment change (e.g. the
    broker image being added or removed) takes effect on the next acquire
    instead of living out the cache TTL — up to 300s for a confirmed
    non-broker. Only the cached observation is dropped; an in-flight probe is
    left alone and repopulates the cache with a fresh observation.
    """
    key = (provisioner_url.rstrip("/"), (api_key or "").strip())
    with _LARK_BROKER_MODE_CACHE_LOCK:
        cache = getattr(sandbox_lark_broker_active, "_cache", None)
        if cache:
            cache.pop(key, None)


@dataclass(frozen=True)
class _LarkCredentialSnapshot:
    """Credential-derived status fields captured under ``_lark_credential_lock``.

    Mutation endpoints must snapshot these fields in the same critical section
    that commits the credential change; the slower, credential-independent
    runtime probe can then run after the lock is released without letting a
    concurrent app switch or auth flow mix newer credential state (or cleared
    tokens) into the response for the just-completed mutation.
    """

    app_config: dict[str, str | bool | None]
    auth: LarkAuthProbe


def _read_lark_credential_snapshot(user_id: str, *, verify_auth: bool) -> _LarkCredentialSnapshot:
    """Read the credential-derived status fields; call under the credential lock."""
    return _LarkCredentialSnapshot(
        app_config=read_lark_app_config(user_id),
        auth=probe_lark_auth(user_id, verify=verify_auth),
    )


def get_lark_integration_status(
    user_id: str,
    config: AppConfig,
    *,
    verify_auth: bool = False,
    check_latest: bool = False,
    check_runtime: bool = False,
    credential_snapshot: _LarkCredentialSnapshot | None = None,
) -> LarkIntegrationStatus:
    root = lark_integration_root(user_id)
    manifest = _read_manifest(root)
    if credential_snapshot is None:
        credential_snapshot = _read_lark_credential_snapshot(user_id, verify_auth=verify_auth)
    app_config = credential_snapshot.app_config
    expected = _manifest_skill_names(manifest)
    installed_skills = tuple(sorted(name for name in expected if (root / name / SKILL_MD_FILE).is_file()))
    enabled_skills = tuple(sorted(_enabled_lark_skill_names(user_id, config).intersection(installed_skills)))
    manifest_version = str(manifest.get("version")) if manifest else None
    cli = probe_lark_cli()
    latest_available = _cached_latest_lark_cli_version() if check_latest else None
    runtime_mode, runtime_ready, runtime_detail, runtime_probed = _resolve_sandbox_runtime_readiness(config, probe=check_runtime)
    return LarkIntegrationStatus(
        installed=bool(manifest) and "lark-shared" in installed_skills,
        version=manifest_version or FALLBACK_LARK_CLI_VERSION,
        manifest_version=manifest_version,
        latest_available_version=latest_available,
        runtime_version_mismatch=_versions_drifted(manifest_version, cli.version),
        app_configured=bool(app_config["configured"]),
        app_id=app_config["app_id"],
        app_brand=app_config["brand"],
        skills_expected=len(expected),
        skills_installed=len(installed_skills),
        installed_skills=installed_skills,
        enabled_skills=enabled_skills,
        install_path=str(root),
        cli=cli,
        auth=credential_snapshot.auth,
        sandbox_runtime_mode=runtime_mode,
        sandbox_runtime_probed=runtime_probed,
        sandbox_runtime_ready=runtime_ready,
        sandbox_runtime_detail=runtime_detail,
    )


def _get_lark_mutation_status(
    user_id: str,
    config: AppConfig,
    *,
    verify_auth: bool = False,
    credential_snapshot: _LarkCredentialSnapshot | None = None,
) -> LarkIntegrationStatus:
    """Build a mutation response with the same runtime probe used by the GET route.

    Pass ``credential_snapshot`` (captured under ``_lark_credential_lock`` right
    after the mutation) so the credential-derived fields stay tied to the
    committed change while the independent runtime probe runs unlocked; without
    it, a concurrent app switch or auth flow landing during that probe could
    clear the new tokens or mix a newer ``app_id``/auth state into this
    response.
    """
    return get_lark_integration_status(
        user_id,
        config,
        verify_auth=verify_auth,
        check_runtime=True,
        credential_snapshot=credential_snapshot,
    )


def _normalize_version(value: str | None) -> str | None:
    """Extract a comparable ``major.minor.patch`` from a version-ish string."""
    if not value:
        return None
    match = re.search(r"\d+\.\d+\.\d+", value)
    return match.group(0) if match else None


def _versions_drifted(manifest_version: str | None, cli_version: str | None) -> bool:
    """True when both versions are known and their numeric cores differ.

    The manifest records the installed skill-pack version; ``cli_version`` is
    the Gateway runtime ``lark-cli`` binary. Unknown on either side means we
    cannot claim a mismatch, so we stay quiet.
    """
    left = _normalize_version(manifest_version)
    right = _normalize_version(cli_version)
    if left is None or right is None:
        return False
    return left != right


def _resolve_runtime_lark_cli_version() -> str:
    """Resolve the skill-pack version that matches the Gateway runtime CLI.

    Managed Lark skills are executed by the server-side ``lark-cli`` binary, so
    integration installs should align to that binary rather than blindly taking
    GitHub's newest release. Packaged deployments install the pinned fallback in
    the Gateway image; local/dev deployments can override this by putting a
    newer ``lark-cli`` on the Gateway PATH and restarting the backend.
    """
    cli = probe_lark_cli()
    version = _normalize_version(cli.version)
    return f"v{version}" if version is not None else FALLBACK_LARK_CLI_VERSION


def read_lark_app_config(user_id: str) -> dict[str, str | bool | None]:
    ensure_lark_cli_credential_tree(user_id)
    config_path = lark_cli_config_dir(user_id) / "config.json"
    if not config_path.is_file():
        return {"configured": False, "app_id": None, "brand": None}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"configured": False, "app_id": None, "brand": None}
    if not isinstance(data, dict):
        return {"configured": False, "app_id": None, "brand": None}
    apps = data.get("apps")
    if not isinstance(apps, list) or not apps:
        return {"configured": False, "app_id": None, "brand": None}
    current = data.get("currentApp")
    app = None
    if isinstance(current, str) and current:
        app = next((candidate for candidate in apps if isinstance(candidate, dict) and (candidate.get("name") == current or candidate.get("appId") == current)), None)
    if app is None:
        app = apps[0] if isinstance(apps[0], dict) else None
    if not isinstance(app, dict):
        return {"configured": False, "app_id": None, "brand": None}
    app_id = str(app.get("appId") or "").strip()
    app_secret = app.get("appSecret")
    brand = str(app.get("brand") or "feishu").strip() or "feishu"
    return {"configured": bool(app_id and app_secret), "app_id": app_id or None, "brand": brand}


def install_lark_integration(
    user_id: str,
    config: AppConfig,
    *,
    source_archive: str | Path | None = None,
) -> LarkInstallResult:
    """Validate the entire upgrade before replacing any live directories.

    Installer errors roll back completed moves. Existing readers do not hold
    the writer lock, and independent renames do not guarantee crash atomicity.
    """
    with _lark_update() as update:
        previous = _read_manifest(lark_integration_root())
        previous_content_sha = previous.get("content_sha256") if previous else None
        override = source_archive if source_archive is not None else (os.getenv(LARK_CLI_SOURCE_ARCHIVE_ENV) or None)
        expected = None
        version = None
        if override is not None:
            archive_path = Path(override)
        else:
            cli = _ensure_managed_gateway_lark_cli(update)
            runtime_version = _normalize_version(cli.version)
            if runtime_version is None:
                raise ValueError("Cannot match a skill pack to the installed Lark CLI version.")
            expected = _list_lark_skills(cli)
            version = f"v{runtime_version}"
            archive_path = _download_lark_archive(version)

        try:
            installed_skills, content_sha, version = _stage_lark_skills(update, archive_path, version=version, expected=expected)
        finally:
            if override is None:
                with suppress(OSError):
                    archive_path.unlink(missing_ok=True)

        if _lark_cli_sandbox_runtime_mode(config) == "local_mount":
            _ensure_managed_sandbox_lark_cli(version, update)

    # Install does not change credentials, but it shares the mutation-status
    # discipline: snapshot the credential-derived fields under the credential
    # lock so a concurrent app switch or auth flow landing during the unlocked
    # runtime probe cannot mix newer credential state into this response. The
    # snapshot's auth probe runs `lark-cli auth status` as a subprocess
    # (worst case its 8s timeout), so a concurrent same-user mutation may now
    # wait on the lock for that duration — an accepted trade-off since install
    # itself never mutates credentials.
    with _lark_credential_lock(user_id):
        credential_snapshot = _read_lark_credential_snapshot(user_id, verify_auth=False)
    status = _get_lark_mutation_status(user_id, config, credential_snapshot=credential_snapshot)
    content_changed = previous_content_sha is not None and previous_content_sha != content_sha
    message = f"Installed {len(installed_skills)} Lark/Feishu skills."
    if content_changed:
        message += " Skill content changed since the previous install."
    return LarkInstallResult(
        success=True,
        installed_skills=installed_skills,
        status=status,
        message=message,
    )


def _lark_cli_sandbox_runtime_mode(config: AppConfig) -> LarkCliRuntimeMode:
    """Resolve the lark-cli runtime mode from the supplied sandbox config.

    The supplied config is authoritative. Provider runtime checks pass their
    pinned startup sandbox config here, while config-less install, diagnostic,
    and status callers follow the current config, including after a
    ``config.yaml`` hot reload.
    """
    return resolve_sandbox_capabilities(getattr(config, "sandbox", None)).lark_cli_runtime_mode


def _sandbox_config_value(config: AppConfig, key: str) -> str:
    """Read a sandbox config value as a string, tolerating dict/attr configs."""
    sandbox = getattr(config, "sandbox", None)
    value = getattr(sandbox, key, None)
    if value is None and isinstance(sandbox, dict):
        value = sandbox.get(key)
    return str(value).strip() if value else ""


def _probe_provisioner_capabilities(config: AppConfig, *, timeout: float = 5.0) -> dict[str, bool] | None:
    """Best-effort read of the provisioner's lark-cli capabilities.

    Returns the capability dict when the provisioner answers, or None when it
    can't be reached. Used both for the status readiness signal and to select
    broker vs. binary mode when provisioning. Failures mean unknown; status
    callers can report "not ready", while provisioning must fail closed.
    """
    base = _sandbox_config_value(config, "provisioner_url")
    if not base:
        return None
    api_key = _sandbox_config_value(config, "provisioner_api_key")
    headers = {"X-API-Key": api_key} if api_key else {}
    url = f"{base.rstrip('/')}/api/capabilities"
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "deer-flow", **headers})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, dict) or any(not isinstance(payload.get(key), bool) for key in ("lark_cli_init_image", "lark_cli_broker_image")):
            return None
        return {
            "lark_cli_init_image": payload["lark_cli_init_image"],
            "lark_cli_broker_image": payload["lark_cli_broker_image"],
        }
    except Exception:
        return None


def start_lark_config(user_id: str, *, brand: str = "feishu") -> LarkConfigStartResult:
    """Start the browser flow that creates/binds a Lark OAuth app for this user."""
    parsed_brand = _normalize_lark_brand(brand)
    with _lark_credential_lock(user_id):
        generation = _advance_lark_flow_generation_locked(user_id)
    begin_data = _request_lark_app_registration_begin(parsed_brand)
    user_code = str(begin_data.get("user_code") or "").strip()
    device_code = str(begin_data.get("device_code") or "").strip()
    if not user_code or not device_code:
        raise ValueError("Lark app registration did not return a user_code and device_code.")
    verification_url = _build_lark_config_verification_url(parsed_brand, user_code)
    return LarkConfigStartResult(
        verification_url=verification_url,
        device_code=device_code,
        generation=generation,
        expires_in=_int_or_none(begin_data.get("expires_in")),
        interval=_int_or_none(begin_data.get("interval")),
        user_code=user_code,
        brand=parsed_brand,
    )


def complete_lark_config(
    user_id: str,
    config: AppConfig,
    *,
    device_code: str,
    generation: str,
    brand: str = "feishu",
    interval: int | None = None,
    expires_in: int | None = None,
) -> LarkConfigCompleteResult:
    """Complete app registration and persist app credentials through lark-cli."""
    device_code = device_code.strip()
    if not device_code:
        raise ValueError("device_code is required.")
    parsed_brand = _normalize_lark_brand(brand)
    with _lark_credential_lock(user_id):
        generation = _require_lark_flow_generation_locked(user_id, generation)
    result = _poll_lark_app_registration(
        device_code=device_code,
        brand=parsed_brand,
        interval=interval or 5,
        expires_in=expires_in or 300,
    )
    if not result.get("client_secret") and _tenant_brand(result) == "lark":
        # Lark CLI starts polling on the Feishu accounts host for both brands.
        # For Lark tenants that response can include user_info.tenant_brand and
        # client_id but omit client_secret; polling the Lark accounts host with
        # the same device_code returns the complete app credentials.
        result = _poll_lark_app_registration(
            device_code=device_code,
            brand="lark",
            interval=interval or 5,
            expires_in=expires_in or 300,
        )

    app_id = str(result.get("client_id") or "").strip()
    app_secret = str(result.get("client_secret") or "").strip()
    final_brand = _tenant_brand(result) or parsed_brand
    if not app_id or not app_secret:
        raise ValueError("Lark app registration succeeded but did not return app credentials.")

    with _lark_credential_lock(user_id):
        generation = _require_lark_flow_generation_locked(user_id, generation)
        _replace_lark_app_credentials_locked(
            user_id,
            app_id=app_id,
            app_secret=app_secret,
            brand=final_brand,
        )
        credential_snapshot = _read_lark_credential_snapshot(user_id, verify_auth=False)
    status = _get_lark_mutation_status(user_id, config, credential_snapshot=credential_snapshot)
    return LarkConfigCompleteResult(
        success=True,
        status=status,
        message="Lark/Feishu connection setup completed.",
        generation=generation,
    )


def set_lark_app_credentials(
    user_id: str,
    config: AppConfig,
    *,
    app_id: str,
    app_secret: str,
    brand: str = "feishu",
) -> LarkConfigCompleteResult:
    """Atomically switch this user's app and revoke the previous OAuth token."""
    app_id = app_id.strip()
    app_secret = app_secret.strip()
    if not app_id:
        raise ValueError("app_id is required.")
    if not app_secret:
        raise ValueError("app_secret is required.")
    parsed_brand = brand.strip().lower()
    if parsed_brand not in {"feishu", "lark"}:
        raise ValueError("brand must be feishu or lark.")

    with _lark_credential_lock(user_id):
        _validate_lark_app_credentials_with_cli(app_id=app_id, app_secret=app_secret, brand=parsed_brand)
        generation = _advance_lark_flow_generation_locked(user_id)
        _replace_lark_app_credentials_locked(
            user_id,
            app_id=app_id,
            app_secret=app_secret,
            brand=parsed_brand,
        )
        credential_snapshot = _read_lark_credential_snapshot(user_id, verify_auth=False)
    status = _get_lark_mutation_status(user_id, config, credential_snapshot=credential_snapshot)
    return LarkConfigCompleteResult(
        success=True,
        status=status,
        message="Lark/Feishu app switched. Reconnect to authorize the new app.",
        generation=generation,
    )


# Single-flight device-login runs.
#
# ``lark-cli auth login --device-code`` performs a non-atomic transaction:
# poll the IdP, redeem the device code, fetch user info, then persist the
# credentials. Redeeming is externally visible and irreversible (the code is
# single-use), so killing the process mid-transaction strands the flow: the
# code is consumed but nothing was saved, and a retry with the same code fails
# with ``device_code is invalid``. The process lifecycle is therefore owned by
# the flow generation — one shared background run per ``(user_id,
# generation)`` that polls attach to — and never by an HTTP request's wait
# budget.
#
# ``GATEWAY_WORKERS > 1`` has no request affinity, so the same single-flight is
# mirrored onto the filesystem: the owner records its CLI in a per-generation
# marker file and publishes the outcome in a result file (first writer wins)
# before removing the marker. Polls landing on a non-owner worker wait on
# those files instead of spawning a second CLI, and supersession terminates
# the marker's CLI, so a login owned by one worker cannot keep writing
# credentials after another worker replaced the flow.

# A login attempt is only terminated by the flow lifecycle (superseding
# generation, device-code reissue, or test teardown) or by this reaper bound,
# which comfortably covers the device code's server-side lifetime.
_LARK_LOGIN_ATTEMPT_MAX_SECONDS = 600

# Bound an unpublished result after the CLI is first observed to have exited.
# Login duration itself must never consume this publication grace.
_LARK_LOGIN_OWNER_ALIVE_GRACE_SECONDS = 10.0

# A finished run's outcome stays attachable briefly so late/duplicate polls
# return the same result instead of re-consuming an already-redeemed code.
_LARK_LOGIN_RUN_RETENTION_SECONDS = 120.0

_LARK_LOGIN_WAIT_TIMEOUT_MESSAGE = "Timed out waiting for Lark/Feishu authorization. Complete authorization in the browser, then try again."
_LARK_LOGIN_RESULT_UNAVAILABLE_MESSAGE = "The Lark authorization attempt ended without a durable result. Restart the authorization flow."

# Poll cadence for waiters attached to a login run owned by another worker.
_LARK_LOGIN_FOREIGN_POLL_SECONDS = 0.2

_LARK_LOGIN_OUTCOME_PENDING = object()

_LARK_LOGIN_RUNS: dict[tuple[str, str], _LarkLoginRun] = {}
_LARK_LOGIN_RUNS_LOCK = threading.Lock()


class _LarkLoginRun:
    """One device-login CLI execution owned by its flow generation."""

    def __init__(self, user_id: str, generation: str, device_code: str) -> None:
        self.user_id = user_id
        self.generation = generation
        self.device_code = device_code
        self.done = threading.Event()
        # Serializes outcome publication: supersession takes the lock and wins
        # deterministically once it has fired, even over a completed outcome.
        self.outcome_lock = threading.Lock()
        self.outcome: dict[str, Any] | BaseException | object = _LARK_LOGIN_OUTCOME_PENDING
        self.process: subprocess.Popen[str] | None = None
        self.thread: threading.Thread | None = None
        self.finished_at: float | None = None


class _ForeignLarkLoginRun:
    """A login run owned by another Gateway worker, tracked via its marker file."""

    def __init__(self, user_id: str, generation: str, device_code: str) -> None:
        self.user_id = user_id
        self.generation = generation
        self.device_code = device_code


def _lark_login_code_digest(device_code: str) -> str:
    """Stable non-secret fingerprint of a device code for markers and the fence."""
    return hashlib.sha256(device_code.encode("utf-8")).hexdigest()[:16]


def _lark_login_marker_path(user_id: str, generation: str, device_code_digest: str) -> Path:
    return _lark_cli_credential_root(user_id) / f".login-run-{generation}-{device_code_digest}.json"


def _lark_login_result_path(user_id: str, generation: str, device_code_digest: str) -> Path:
    return _lark_cli_credential_root(user_id) / f".login-result-{generation}-{device_code_digest}.json"


def _pid_alive(pid: int | None) -> bool:
    if pid is None:
        return False
    if os.name == "nt":  # pragma: no cover - Windows fallback
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _terminate_pid(pid: int | None) -> None:
    if pid is None:
        return
    if os.name == "nt":  # pragma: no cover - Windows fallback
        with suppress(OSError):
            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            handle = kernel32.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
            if handle:
                kernel32.TerminateProcess(handle, 1)
                kernel32.CloseHandle(handle)
        return
    # POSIX: the login CLI is its own session/group leader, so kill the whole
    # group — but only while the pid still matches that shape. Between the
    # owner reaping the CLI and the marker sweep, the pid can be recycled; a
    # recycled pid that landed in this worker's own group (any plain
    # subprocess child) must never be group-killed.
    with suppress(OSError):
        if _pid_alive(pid) and os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGKILL)


def _write_lark_login_marker_locked(user_id: str, run: _LarkLoginRun) -> None:
    ensure_lark_cli_credential_tree(user_id)
    cli_pid = run.process.pid if run.process is not None else None
    payload = {
        "generation": run.generation,
        "device_code_digest": _lark_login_code_digest(run.device_code),
        "cli_pid": cli_pid if isinstance(cli_pid, int) else None,
        "owner_pid": os.getpid(),
        "created_at": time.time(),
    }
    _write_json_file_atomic(_lark_login_marker_path(run.user_id, run.generation, payload["device_code_digest"]), payload)


def _read_live_lark_login_marker_locked(user_id: str, generation: str, device_code: str) -> dict[str, Any] | None:
    """Return an attachable marker, rejecting an abandoned attempt (credential lock held).

    CLI exit alone does not end ownership: the owner still has to re-harden the
    credential tree and publish the result before the marker may be swept. A
    marker whose CLI is dead but whose owner is alive with no result published
    is still live, so a foreign poll in that exit-to-publication window waits
    instead of spawning a second login for the same device code.
    """
    digest = _lark_login_code_digest(device_code)
    path = _lark_login_marker_path(user_id, generation, digest)
    marker = _read_json_object_file(path)
    if marker is None:
        return None
    if isinstance(marker.get("outcome"), dict):
        return marker
    cli_pid = marker.get("cli_pid")
    owner_pid = marker.get("owner_pid")
    cli_alive = _pid_alive(cli_pid) if isinstance(cli_pid, int) else False
    owner_alive = _pid_alive(owner_pid) if isinstance(owner_pid, int) else False
    created_at = marker.get("created_at")
    fresh = isinstance(created_at, (int, float)) and time.time() - created_at <= _LARK_LOGIN_ATTEMPT_MAX_SECONDS
    result_published = _lark_login_result_path(user_id, generation, digest).is_file()
    if result_published:
        return marker
    if cli_alive and owner_alive and fresh:
        return marker
    if owner_alive and not cli_alive:
        exit_observed_at = marker.get("cli_exit_observed_at")
        if not isinstance(exit_observed_at, (int, float)):
            # The credential lock serializes peers establishing this deadline.
            marker["cli_exit_observed_at"] = time.time()
            ensure_lark_cli_credential_tree(user_id)
            _write_json_file_atomic(path, marker)
            return marker
        if time.time() - exit_observed_at <= _LARK_LOGIN_OWNER_ALIVE_GRACE_SECONDS:
            return marker
    if cli_alive:
        _terminate_pid(cli_pid)
    # A dead attempt may have redeemed its single-use code. Keep the marker
    # until supersession so another poll cannot silently retry that code.
    raise ValueError(_LARK_LOGIN_RESULT_UNAVAILABLE_MESSAGE)


def _write_lark_login_result_once(user_id: str, generation: str, device_code_digest: str, payload: dict[str, Any]) -> bool:
    """Publish atomically if absent; caller holds the cross-worker credential lock."""
    ensure_lark_cli_credential_tree(user_id)
    path = _lark_login_result_path(user_id, generation, device_code_digest)
    if path.exists():
        return False
    _write_json_file_atomic(path, payload)
    return True


def _publish_lark_login_outcome_locked(user_id: str, generation: str, digest: str, outcome: dict[str, Any] | BaseException) -> dict[str, Any] | BaseException:
    """Publish or retain a terminal failure without abandoning cleanup (credential lock held)."""
    result_path = _lark_login_result_path(user_id, generation, digest)
    marker_path = _lark_login_marker_path(user_id, generation, digest)
    marker = _read_json_object_file(marker_path) or {"generation": generation, "device_code_digest": digest}
    previous = marker.get("outcome")
    if isinstance(previous, dict) and not isinstance(outcome, LarkFlowSupersededError):
        outcome = _lark_login_outcome_from_payload(previous, fallback=outcome)
    try:
        _write_lark_login_result_once(user_id, generation, digest, _lark_login_result_payload(outcome))
    except Exception:
        logger.exception("Failed to publish the Lark login result.")
    published = _read_json_object_file(result_path)
    if published is not None:
        outcome = _lark_login_outcome_from_payload(published, fallback=outcome)
        try:
            marker_path.unlink(missing_ok=True)
        except OSError:
            logger.exception("Failed to remove a finished Lark login marker.")
        return outcome

    # A result write may fail after the CLI already redeemed the code. Retain
    # a terminal receipt on the existing marker instead of exposing an empty
    # slot that another worker could fill with a second CLI.
    if not isinstance(outcome, LarkFlowSupersededError):
        outcome = ValueError(_LARK_LOGIN_RESULT_UNAVAILABLE_MESSAGE)
    if isinstance(previous, dict) and not isinstance(outcome, LarkFlowSupersededError):
        return _lark_login_outcome_from_payload(previous, fallback=outcome)
    marker["outcome"] = _lark_login_result_payload(outcome)
    try:
        ensure_lark_cli_credential_tree(user_id)
        _write_json_file_atomic(marker_path, marker)
    except Exception:
        # If even the fallback cannot be written, the original marker still
        # prevents respawning; its exit-observation grace bounds foreign waits.
        logger.exception("Failed to retain the Lark login failure on its marker.")
    return outcome


def _lark_login_result_payload(outcome: dict[str, Any] | BaseException) -> dict[str, Any]:
    if isinstance(outcome, dict):
        return {"ok": True}
    if isinstance(outcome, LarkFlowSupersededError):
        return {"ok": False, "kind": "superseded", "error": str(outcome)}
    if isinstance(outcome, TimeoutError):
        return {"ok": False, "kind": "timeout", "error": str(outcome)}
    return {"ok": False, "kind": "value", "error": str(outcome)}


def _lark_login_outcome_from_payload(payload: dict[str, Any], *, fallback: dict[str, Any] | BaseException) -> dict[str, Any] | BaseException:
    if payload.get("ok"):
        return fallback if isinstance(fallback, dict) else {}
    kind = payload.get("kind")
    message = str(payload.get("error") or "Lark authorization failed.")
    if kind == "superseded":
        return LarkFlowSupersededError(message)
    if kind == "timeout":
        return TimeoutError(message)
    return ValueError(message)


def _await_lark_login_result(user_id: str, generation: str, device_code: str, wait_timeout_seconds: int) -> dict[str, Any]:
    """Wait for a login run owned by another worker to publish its outcome."""
    deadline = time.monotonic() + wait_timeout_seconds
    marker_path = _lark_login_marker_path(user_id, generation, _lark_login_code_digest(device_code))
    result_path = _lark_login_result_path(user_id, generation, _lark_login_code_digest(device_code))
    while True:
        payload = _read_json_object_file(result_path)
        if payload is not None:
            return payload
        marker = _read_json_object_file(marker_path)
        if marker is None:
            # The owner publishes before removing its marker; re-read to
            # cover publication between the first read and marker removal.
            return _read_json_object_file(result_path) or {"ok": False, "kind": "value", "error": _LARK_LOGIN_RESULT_UNAVAILABLE_MESSAGE}
        terminal = marker.get("outcome")
        if isinstance(terminal, dict):
            return terminal
        with _lark_credential_lock(user_id):
            _read_live_lark_login_marker_locked(user_id, generation, device_code)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(_LARK_LOGIN_WAIT_TIMEOUT_MESSAGE)
        time.sleep(min(_LARK_LOGIN_FOREIGN_POLL_SECONDS, remaining))


def _reraise_lark_login_outcome(outcome: BaseException) -> None:
    """Re-raise a run outcome as a fresh instance for this waiter.

    Raising the shared instance would append every waiter's raise site to one
    ``__traceback__`` (the frontend polls several times within the retention
    window, from different threads) and let one handler's mutation of the
    exception leak into the others. The shared instance stays as ``__cause__``.
    """
    try:
        fresh = type(outcome)(str(outcome))
    except Exception:
        fresh = ValueError(str(outcome))
    raise fresh from outcome


def _spawn_lark_login_process(args: list[str], *, user_id: str) -> subprocess.Popen[str]:
    """Process factory for the backgrounded device-login CLI (test seam).

    The CLI runs in its own process group/session so lifecycle termination
    (supersession, reaper) fences wrapper children as well, not only the
    direct process.
    """
    group_kwargs: dict[str, Any] = {}
    if os.name == "nt":  # pragma: no cover - Windows fallback
        group_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        group_kwargs["start_new_session"] = True
    return subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding=LARK_CLI_SUBPROCESS_ENCODING,
        errors="replace",
        env=lark_cli_env(user_id),
        **group_kwargs,
    )


def _lark_login_run_worker(run: _LarkLoginRun) -> None:
    process = run.process
    assert process is not None
    outcome: dict[str, Any] | BaseException
    try:
        try:
            stdout, stderr = process.communicate(timeout=_LARK_LOGIN_ATTEMPT_MAX_SECONDS)
        except subprocess.TimeoutExpired:
            pid = process.pid if isinstance(process.pid, int) else None
            if pid is not None:
                _terminate_pid(pid)
            else:
                with suppress(OSError):
                    process.kill()
            process.communicate()
            outcome = TimeoutError(_LARK_LOGIN_WAIT_TIMEOUT_MESSAGE)
        else:
            try:
                outcome = _lark_cli_json_result(process.returncode, stdout, stderr, allow_empty_success=True)
            except BaseException as exc:
                outcome = exc
    except BaseException as exc:
        outcome = exc
    try:
        # Mirror ``_run_lark_cli_json``: re-harden any plaintext token files
        # the CLI wrote before the run is observable as finished.
        try:
            ensure_lark_cli_credential_tree(run.user_id)
        except Exception as hardening_exc:
            logger.exception("Failed to re-harden the Lark credential tree after a device login attempt.")
            if isinstance(outcome, dict):
                outcome = hardening_exc
        with _lark_credential_lock(run.user_id):
            outcome = _publish_lark_login_outcome_locked(run.user_id, run.generation, _lark_login_code_digest(run.device_code), outcome)
    except Exception:
        logger.exception("Failed to finalize the Lark login attempt.")
        outcome = ValueError(_LARK_LOGIN_RESULT_UNAVAILABLE_MESSAGE)
    finally:
        with run.outcome_lock:
            if run.outcome is _LARK_LOGIN_OUTCOME_PENDING:
                run.outcome = outcome
            run.finished_at = time.monotonic()
            run.done.set()


def _prune_lark_login_runs_locked() -> None:
    now = time.monotonic()
    for key, run in list(_LARK_LOGIN_RUNS.items()):
        if run.done.is_set() and run.finished_at is not None and now - run.finished_at > _LARK_LOGIN_RUN_RETENTION_SECONDS:
            _LARK_LOGIN_RUNS.pop(key, None)


def _prune_lark_login_files_locked(user_id: str) -> None:
    """Drop expired cross-worker result files (caller holds the credential lock)."""
    root = _lark_cli_credential_root(user_id)
    now = time.time()
    for path in root.glob(".login-result-*.json"):
        with suppress(OSError):
            if now - path.stat().st_mtime > _LARK_LOGIN_RUN_RETENTION_SECONDS:
                path.unlink()


def _require_matching_device_code(run: _LarkLoginRun, device_code: str) -> None:
    if run.device_code != device_code:
        raise ValueError("The provided device_code does not match the in-flight Lark authorization flow.")


def _lark_login_run_is_stale(run: _LarkLoginRun) -> bool:
    """Whether the flow's shared state has moved past this run's device code.

    The registry is process-local, but ``start_lark_auth`` may be served by a
    different worker: a reissue updates the shared code digest and sweeps the
    marker without touching this worker's registry. A cached entry must be
    revalidated against the shared state before it can reject or satisfy a
    poll. Reads are safe without the credential lock — state writes are atomic.
    """
    state = _read_json_object_file(_lark_flow_state_path(run.user_id))
    digest = state.get("device_code_digest") if state else None
    return isinstance(digest, str) and digest != _lark_login_code_digest(run.device_code)


def _evict_stale_lark_login_run_locked(run: _LarkLoginRun) -> None:
    """Drop a stale registry entry: fence its files, terminate its run, wake waiters as superseded."""
    with _LARK_LOGIN_RUNS_LOCK:
        _LARK_LOGIN_RUNS.pop((run.user_id, run.generation), None)
    # Publish + sweep idempotently: the cross-worker abandon normally did this
    # already, and first-writer-wins keeps a raced worker publication intact.
    digest = _lark_login_code_digest(run.device_code)
    _publish_lark_login_outcome_locked(run.user_id, run.generation, digest, LarkFlowSupersededError("This Lark integration flow was superseded by a newer action."))
    process = run.process
    if process is not None and process.poll() is None:
        pid = getattr(process, "pid", None)
        if isinstance(pid, int):
            _terminate_pid(pid)
        else:
            with suppress(OSError):
                process.kill()
    with run.outcome_lock:
        run.outcome = LarkFlowSupersededError("This Lark integration flow was superseded by a newer action.")
        if run.finished_at is None:
            run.finished_at = time.monotonic()
        run.done.set()


def _get_or_start_lark_login_run(user_id: str, *, generation: str, device_code: str) -> _LarkLoginRun | _ForeignLarkLoginRun:
    """Return the single login run for this flow, spawning it on first poll.

    Every later poll for the same ``(user_id, generation)`` attaches to the
    shared run — in-process through the registry, cross-worker through the
    marker/result files. Spawning holds the credential lock so the generation
    and device-code checks, the CLI launch, the marker write and the registry
    insert stay atomic with respect to flow supersession (which takes the same
    lock before abandoning runs).
    """
    key = (user_id, generation)
    with _LARK_LOGIN_RUNS_LOCK:
        _prune_lark_login_runs_locked()
        existing = _LARK_LOGIN_RUNS.get(key)
        if existing is not None and not _lark_login_run_is_stale(existing):
            _require_matching_device_code(existing, device_code)
            return existing

    with _lark_credential_lock(user_id):
        _require_lark_flow_generation_locked(user_id, generation)
        _require_current_lark_device_code_locked(user_id, device_code)
        path = _require_lark_cli_path()
        stale = None
        with _LARK_LOGIN_RUNS_LOCK:
            existing = _LARK_LOGIN_RUNS.get(key)
            if existing is not None:
                if _lark_login_run_is_stale(existing):
                    stale = existing
                else:
                    _require_matching_device_code(existing, device_code)
                    return existing
        if stale is not None:
            _evict_stale_lark_login_run_locked(stale)
        _prune_lark_login_files_locked(user_id)
        if _lark_login_result_path(user_id, generation, _lark_login_code_digest(device_code)).is_file() or _read_live_lark_login_marker_locked(user_id, generation, device_code) is not None:
            # Another Gateway worker owns (or just finished) this run.
            return _ForeignLarkLoginRun(user_id, generation, device_code)
        run = _LarkLoginRun(user_id, generation, device_code)
        args = [path, "auth", "login", "--device-code", device_code, "--json"]
        run.thread = threading.Thread(target=_lark_login_run_worker, args=(run,), name=f"lark-login-{generation[:8]}", daemon=True)
        try:
            # Reserve shared storage before starting an irreversible device
            # login, then record its pid before exposing it to local waiters.
            _write_lark_login_marker_locked(user_id, run)
            run.process = _spawn_lark_login_process(args, user_id=user_id)
            _write_lark_login_marker_locked(user_id, run)
            with _LARK_LOGIN_RUNS_LOCK:
                _LARK_LOGIN_RUNS[key] = run
            run.thread.start()
        except BaseException as exc:
            process = run.process
            if process is not None:
                try:
                    if process.poll() is None:
                        pid = getattr(process, "pid", None)
                        if isinstance(pid, int):
                            _terminate_pid(pid)
                        process.kill()
                    if not run.thread.is_alive():
                        process.communicate(timeout=10)
                except Exception:
                    logger.exception("Failed to reap a Lark login whose startup failed.")
            try:
                _publish_lark_login_outcome_locked(user_id, generation, _lark_login_code_digest(device_code), exc)
            finally:
                with _LARK_LOGIN_RUNS_LOCK:
                    _LARK_LOGIN_RUNS.pop(key, None)
                with run.outcome_lock:
                    run.outcome = exc
                    run.finished_at = time.monotonic()
                    run.done.set()
            raise
        return run


def _abandon_lark_login_runs(user_id: str) -> None:
    """Terminate every login run for ``user_id`` and wake its waiters as superseded.

    Covers both this process's registry and CLI runs owned by other Gateway
    workers (via their marker files), so a flow switch on any worker fences
    credential writes for the lifetime of every login.
    """
    with _LARK_LOGIN_RUNS_LOCK:
        victims = [run for run in _LARK_LOGIN_RUNS.values() if run.user_id == user_id]
        for run in victims:
            _LARK_LOGIN_RUNS.pop((run.user_id, run.generation), None)
    # Publish "superseded" before killing so the owner's worker keeps it over
    # the killed CLI's exit error (first writer wins).
    root = _lark_cli_credential_root(user_id)
    for marker_path in root.glob(".login-run-*.json"):
        marker = _read_json_object_file(marker_path)
        if marker is None:
            marker_path.unlink(missing_ok=True)
            continue
        generation = str(marker.get("generation") or "")
        device_code_digest = str(marker.get("device_code_digest") or "")
        if generation and device_code_digest:
            _publish_lark_login_outcome_locked(user_id, generation, device_code_digest, LarkFlowSupersededError("This Lark integration flow was superseded by a newer action."))
        cli_pid = marker.get("cli_pid")
        _terminate_pid(cli_pid if isinstance(cli_pid, int) else None)
    for run in victims:
        process = run.process
        if process is not None and process.poll() is None:
            pid = getattr(process, "pid", None)
            if isinstance(pid, int):
                _terminate_pid(pid)
            else:
                with suppress(OSError):
                    process.kill()
        with run.outcome_lock:
            # Supersession wins deterministically once fired — even over a
            # completed outcome the worker published first.
            run.outcome = LarkFlowSupersededError("This Lark integration flow was superseded by a newer action.")
            if run.finished_at is None:
                run.finished_at = time.monotonic()
            run.done.set()


def _clear_lark_login_runs_for_tests() -> None:
    """Kill and reap every tracked login run; used by test teardown only."""
    with _LARK_LOGIN_RUNS_LOCK:
        runs = list(_LARK_LOGIN_RUNS.values())
        _LARK_LOGIN_RUNS.clear()
    for run in runs:
        process = run.process
        if process is not None and process.poll() is None:
            with suppress(OSError):
                process.kill()
        run.done.set()
        if run.thread is not None:
            run.thread.join(timeout=10)


def start_lark_auth(
    user_id: str,
    *,
    domains: tuple[str, ...] = (),
    scope: str | None = None,
    recommend: bool = False,
    generation: str | None = None,
) -> LarkAuthStartResult:
    """Start a non-blocking Lark device authorization flow.

    The returned URL is safe to show in the browser UI or in a chat message.
    ``device_code`` must be sent back to :func:`complete_lark_auth` after the
    user finishes authorization in Lark/Feishu.
    """
    path = _require_lark_cli_path()
    args = [path, "auth", "login", "--no-wait", "--json"]
    if recommend:
        args.append("--recommend")
    if scope:
        args.extend(["--scope", scope])
    for domain in domains:
        if domain:
            args.extend(["--domain", domain])

    with _lark_credential_lock(user_id):
        if generation is None:
            generation = _advance_lark_flow_generation_locked(user_id)
        else:
            generation = _require_lark_flow_generation_locked(user_id, generation)
        data = _run_lark_cli_json(args, user_id=user_id, timeout=20)
        verification_url = str(data.get("verification_url") or data.get("verification_uri_complete") or "").strip()
        device_code = str(data.get("device_code") or "").strip()
        if not verification_url or not device_code:
            raise ValueError("lark-cli did not return a verification_url and device_code.")
        # Fence the flow to the freshly issued code only on mint success: a
        # failed reissue leaves the previous code attachable (base behavior),
        # while a delayed poll for a replaced code can never claim the slot.
        _write_lark_flow_generation_locked(user_id, generation, device_code=device_code)
        # A freshly issued device code replaces any in-flight login run that
        # is still polling a previous code for this flow.
        _abandon_lark_login_runs(user_id)

    return LarkAuthStartResult(
        verification_url=verification_url,
        device_code=device_code,
        generation=generation,
        expires_in=_int_or_none(data.get("expires_in")),
        user_code=str(data.get("user_code") or "") or None,
        hint=str(data.get("hint") or "") or None,
    )


def complete_lark_auth(
    user_id: str,
    config: AppConfig,
    *,
    device_code: str,
    generation: str,
    wait_timeout_seconds: int = LARK_AUTH_COMPLETE_DEFAULT_WAIT_SECONDS,
) -> LarkAuthCompleteResult:
    """Complete a Lark device authorization flow after the user approves it.

    The first poll spawns the device-login CLI once per flow; every later
    poll attaches to that shared run. ``wait_timeout_seconds`` only bounds
    how long this call waits for the run — it never terminates the CLI, so a
    timed-out poll cannot strand a half-completed login (device code redeemed
    at the IdP but credentials not yet persisted).
    """
    device_code = device_code.strip()
    if not device_code:
        raise ValueError("device_code is required.")
    if not LARK_AUTH_COMPLETE_MIN_WAIT_SECONDS <= wait_timeout_seconds <= LARK_AUTH_COMPLETE_MAX_WAIT_SECONDS:
        raise ValueError(f"wait_timeout_seconds must be between {LARK_AUTH_COMPLETE_MIN_WAIT_SECONDS} and {LARK_AUTH_COMPLETE_MAX_WAIT_SECONDS}.")

    run = _get_or_start_lark_login_run(user_id, generation=generation, device_code=device_code)
    if isinstance(run, _ForeignLarkLoginRun):
        payload = _await_lark_login_result(user_id, generation, device_code, wait_timeout_seconds)
        if not payload.get("ok"):
            raise _lark_login_outcome_from_payload(payload, fallback={})
    else:
        if not run.done.wait(timeout=wait_timeout_seconds):
            raise TimeoutError(_LARK_LOGIN_WAIT_TIMEOUT_MESSAGE)
        outcome = run.outcome
        if outcome is _LARK_LOGIN_OUTCOME_PENDING:
            raise TimeoutError(_LARK_LOGIN_WAIT_TIMEOUT_MESSAGE)
        if isinstance(outcome, BaseException):
            _reraise_lark_login_outcome(outcome)

    with _lark_credential_lock(user_id):
        _require_lark_flow_generation_locked(user_id, generation)
        credential_snapshot = _read_lark_credential_snapshot(user_id, verify_auth=True)
    status = _get_lark_mutation_status(user_id, config, verify_auth=True, credential_snapshot=credential_snapshot)
    return LarkAuthCompleteResult(
        success=status.auth.status == "authenticated",
        status=status,
        message="Lark/Feishu authorization completed." if status.auth.status == "authenticated" else (status.auth.message or "Lark/Feishu authorization status is still pending."),
    )


def _resolve_lark_cli_path() -> str | None:
    return _lark_cli_managed_path() or shutil.which("lark-cli")


def _ensure_managed_gateway_lark_cli(update: _LarkUpdate) -> LarkCliProbe:
    """Install/update the DeerFlow-managed Gateway lark-cli.

    This is called by the admin install endpoint so non-technical users do not
    need to install ``@larksuite/cli`` in a terminal. If npm/GitHub are not
    reachable but an existing CLI is already available (managed or on PATH), we
    keep using it and let the skill-pack install align to that runtime version.
    """
    target_version = _resolve_latest_lark_cli_version()
    current = probe_lark_cli()
    current_version = _normalize_version(current.version)
    if current.available and current_version == _normalize_version(target_version):
        return current

    target = lark_cli_managed_gateway_dir()
    try:
        candidate = _install_managed_gateway_lark_cli(target_version, update.stage(target))
        if _normalize_version(candidate.version) != _normalize_version(target_version):
            raise ValueError("Installed Lark CLI does not match the requested version.")
        return candidate
    except Exception:
        update.staged.pop(target, None)
        fallback = probe_lark_cli()
        if fallback.available:
            logger.warning("Could not update managed lark-cli; using existing Gateway lark-cli", exc_info=True)
            return fallback
        raise


def _install_managed_gateway_lark_cli(version: str, install_root: Path) -> LarkCliProbe:
    normalized = _normalize_lark_cli_version_tag(version)
    if normalized is None:
        raise ValueError(f"Invalid Lark CLI npm version: {version!r}")
    npm_version = normalized.removeprefix("v")
    npm = shutil.which("npm")
    if npm is None:
        raise FileNotFoundError("npm is not available on the Gateway; cannot install managed @larksuite/cli.")

    # NOTE: this runs @larksuite/cli's install scripts (postinstall fetches the
    # platform lark-cli binary), so `--ignore-scripts` is not viable here — the
    # CLI would be unusable without it. The tradeoff: an admin-triggered install
    # executes the official package's install scripts (and those of its deps)
    # with Gateway privileges, so a supply-chain compromise of that package is
    # the blast radius. This mirrors the pinned `npm install -g` in the Gateway
    # Dockerfile; both are gated behind the admin install action.
    result = subprocess.run(
        [
            npm,
            "install",
            "--prefix",
            str(install_root),
            "--no-audit",
            "--no-fund",
            f"{LARK_CLI_NPM_PACKAGE}@{npm_version}",
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding=LARK_CLI_SUBPROCESS_ENCODING,
        errors="replace",
        timeout=LARK_CLI_NPM_INSTALL_TIMEOUT_SECONDS,
        env={**os.environ, "npm_config_update_notifier": "false"},
    )
    if result.returncode != 0:
        raw = (result.stderr or result.stdout or "").strip()
        raise ValueError(raw or f"npm install {LARK_CLI_NPM_PACKAGE}@{npm_version} exited with code {result.returncode}")

    path = _lark_cli_managed_path(install_root)
    if path is None:
        raise FileNotFoundError("Managed lark-cli install completed, but no lark-cli binary was found.")
    probe = _probe_lark_cli_at_path(path)
    if not probe.available:
        raise ValueError(probe.error or "Managed lark-cli install did not produce a runnable CLI.")
    return probe


def _require_lark_cli_path() -> str:
    path = _resolve_lark_cli_path()
    if path is None:
        raise FileNotFoundError("lark-cli is not installed on the Gateway. Install the managed Lark integration as an admin, or rebuild the Gateway image with @larksuite/cli installed.")
    return path


def _normalize_lark_brand(brand: str) -> str:
    return "lark" if brand.strip().lower() == "lark" else "feishu"


def _lark_endpoints(brand: str) -> dict[str, str]:
    if _normalize_lark_brand(brand) == "lark":
        return {
            "open": "https://open.larksuite.com",
            "accounts": "https://accounts.larksuite.com",
        }
    return {
        "open": "https://open.feishu.cn",
        "accounts": "https://accounts.feishu.cn",
    }


def _request_lark_app_registration_begin(brand: str) -> dict[str, Any]:
    # lark-cli uses the Feishu accounts endpoint for the begin step, then
    # switches to the tenant brand only if the poll response indicates Lark.
    accounts_url = _lark_endpoints("feishu")["accounts"] + _LARK_APP_REGISTRATION_PATH
    body = urllib.parse.urlencode(
        {
            "action": "begin",
            "archetype": "PersonalAgent",
            "auth_method": "client_secret",
            "request_user_info": "open_id tenant_brand",
        }
    ).encode("utf-8")
    data = _post_lark_form(accounts_url, body)
    if "error" in data:
        raise ValueError(str(data.get("error_description") or data.get("error") or "Lark app registration failed."))
    return data


def _build_lark_config_verification_url(brand: str, user_code: str) -> str:
    base = f"{_lark_endpoints(brand)['open']}/page/cli"
    # lpv/ocv mirror the *runtime* lark-cli client version doing the auth, which
    # is the server-side Gateway binary — not the latest available skill-pack
    # version.
    runtime_version = _resolve_runtime_lark_cli_version()
    query = urllib.parse.urlencode(
        {
            "user_code": user_code,
            "lpv": runtime_version,
            "ocv": runtime_version,
            "from": "cli",
        }
    )
    return f"{base}?{query}"


def _poll_lark_app_registration(
    *,
    device_code: str,
    brand: str,
    interval: int,
    expires_in: int,
) -> dict[str, Any]:
    accounts_url = _lark_endpoints(brand)["accounts"] + _LARK_APP_REGISTRATION_PATH
    deadline = time.monotonic() + min(max(expires_in, 1), LARK_CONFIG_POLL_TIMEOUT_SECONDS)
    poll_interval = max(min(interval, 10), 1)
    last_error = "authorization_pending"
    while time.monotonic() < deadline:
        body = urllib.parse.urlencode({"action": "poll", "device_code": device_code}).encode("utf-8")
        data = _post_lark_form(accounts_url, body)
        if not data.get("error") and data.get("client_id"):
            return data
        error = str(data.get("error") or "")
        last_error = str(data.get("error_description") or error or "Lark app registration is still pending.")
        if error == "authorization_pending":
            time.sleep(poll_interval)
            continue
        if error == "slow_down":
            poll_interval = min(poll_interval + 5, 30)
            time.sleep(poll_interval)
            continue
        raise ValueError(last_error)
    raise TimeoutError(f"Lark app registration is still pending: {last_error}")


def _post_lark_form(url: str, body: bytes) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=LARK_HTTP_TIMEOUT_SECONDS) as response:
            raw = response.read().decode("utf-8")
    except Exception as exc:  # noqa: BLE001 - network boundary
        raise ValueError(f"Lark app registration request failed: {exc}") from exc
    parsed = _parse_json_object(raw)
    if parsed is None:
        raise ValueError("Lark app registration returned non-JSON response.")
    return parsed


def _tenant_brand(result: dict[str, Any]) -> str | None:
    user_info = result.get("user_info")
    if not isinstance(user_info, dict):
        return None
    brand = str(user_info.get("tenant_brand") or "").strip().lower()
    return brand if brand in {"feishu", "lark"} else None


def _lark_cli_env_for_directories(*, config_dir: Path, data_dir: Path) -> dict[str, str]:
    env = {
        **os.environ,
        "LARKSUITE_CLI_CONFIG_DIR": str(config_dir),
        "LARKSUITE_CLI_DATA_DIR": str(data_dir),
        "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1",
        "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1",
    }
    managed_bin = _lark_cli_managed_bin_dir()
    if _lark_cli_managed_path() is not None:
        env["PATH"] = f"{managed_bin}{os.pathsep}{os.environ.get('PATH', '')}"
    return env


def _run_lark_config_init(*, app_id: str, app_secret: str, brand: str, env: dict[str, str]) -> None:
    path = _require_lark_cli_path()
    try:
        result = subprocess.run(
            [path, "config", "init", "--app-id", app_id, "--app-secret-stdin", "--brand", brand],
            input=app_secret + "\n",
            check=False,
            capture_output=True,
            text=True,
            encoding=LARK_CLI_SUBPROCESS_ENCODING,
            errors="replace",
            timeout=15,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("Timed out while saving Lark connection setup.") from exc
    if result.returncode != 0:
        raw = (result.stderr or result.stdout or "").strip()
        parsed = _parse_json_object(raw)
        message = _auth_error_message(parsed) if parsed else raw
        raise ValueError(message or f"lark-cli config init exited with code {result.returncode}")


def _save_lark_app_config_with_cli(user_id: str, *, app_id: str, app_secret: str, brand: str) -> None:
    try:
        _run_lark_config_init(
            app_id=app_id,
            app_secret=app_secret,
            brand=brand,
            env=lark_cli_env(user_id),
        )
    finally:
        ensure_lark_cli_credential_tree(user_id)


def _validate_lark_app_credentials_with_cli(*, app_id: str, app_secret: str, brand: str) -> None:
    """Validate credentials through config init's live tenant-token probe."""
    with _private_lark_temp_dir(prefix=".validating-lark-app-") as root:
        config_dir = root / "config"
        data_dir = root / "data"
        _mkdir_under_private_boundary(config_dir)
        _mkdir_under_private_boundary(data_dir)
        _run_lark_config_init(
            app_id=app_id,
            app_secret=app_secret,
            brand=brand,
            env=_lark_cli_env_for_directories(config_dir=config_dir, data_dir=data_dir),
        )


def _replace_lark_app_credentials_locked(user_id: str, *, app_id: str, app_secret: str, brand: str) -> None:
    ensure_lark_cli_credential_tree(user_id)
    root = _lark_cli_credential_root(user_id)
    with _lark_credential_transaction(user_id, root) as snapshot:
        _clear_directory_contents(lark_cli_data_dir(user_id))
        _save_lark_app_config_with_cli(user_id, app_id=app_id, app_secret=app_secret, brand=brand)
        _revoke_lark_auth_from_snapshot(snapshot)


def _clear_directory_contents(directory: Path) -> None:
    if directory.is_symlink():
        raise ValueError(f"Lark CLI credential path must not be a symlink: {directory}")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    for child in directory.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


@contextmanager
def _lark_credential_transaction(user_id: str, root: Path):
    """Copy the active credential tree to a snapshot and restore on failure.

    The snapshot lives beneath the already-hardened credential *root* (owner-only) rather
    than under the per-user parent namespace that a local principal could mutate, so a
    pathname swap cannot redirect the snapshot to an external location. Only ``config`` and
    ``data`` are snapshotted, keeping both the copy source and destination inside the
    owner-only root.
    """
    ensure_lark_cli_credential_tree(user_id)
    with _private_lark_temp_dir(prefix=".switching-lark-app-", dir=root) as temp_root:
        snapshot = temp_root / "credentials"
        _mkdir_under_private_boundary(snapshot)
        _establish_private_directory_boundary(snapshot)
        for name in ("config", "data"):
            shutil.copytree(root / name, snapshot / name, dirs_exist_ok=True, symlinks=False)
        try:
            yield snapshot
        except Exception:
            _restore_lark_credential_tree(root, snapshot)
            ensure_lark_cli_credential_tree(user_id)
            raise


def _restore_lark_credential_tree(root: Path, snapshot: Path) -> None:
    for name in ("config", "data"):
        target = root / name
        _clear_directory_contents(target)
        shutil.copytree(snapshot / name, target, dirs_exist_ok=True, symlinks=False)


def _revoke_lark_auth_from_snapshot(snapshot: Path) -> None:
    data_dir = snapshot / "data"
    if not any(path.is_file() for path in data_dir.rglob("*")):
        return
    path = _require_lark_cli_path()
    try:
        result = subprocess.run(
            [path, "auth", "logout", "--json"],
            check=False,
            capture_output=True,
            text=True,
            encoding=LARK_CLI_SUBPROCESS_ENCODING,
            errors="replace",
            timeout=15,
            env=_lark_cli_env_for_directories(config_dir=snapshot / "config", data_dir=data_dir),
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("Timed out while revoking the previous Lark authorization.") from exc
    if result.returncode != 0:
        raw = (result.stderr or result.stdout or "").strip()
        parsed = _parse_json_object(raw)
        message = _auth_error_message(parsed) if parsed else raw
        raise ValueError(message or f"lark-cli auth logout exited with code {result.returncode}")


def _run_lark_cli_json(
    args: list[str],
    *,
    user_id: str,
    timeout: int,
    allow_empty_success: bool = False,
) -> dict[str, Any]:
    try:
        try:
            result = subprocess.run(
                args,
                check=False,
                capture_output=True,
                text=True,
                encoding=LARK_CLI_SUBPROCESS_ENCODING,
                errors="replace",
                timeout=timeout,
                env=lark_cli_env(user_id),
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("Timed out waiting for Lark/Feishu authorization. Complete authorization in the browser, then try again.") from exc
    finally:
        # OAuth commands may create new plaintext token files after the
        # pre-command environment guard has run. Re-harden every file even on
        # timeout or CLI failure before returning control to the Gateway.
        ensure_lark_cli_credential_tree(user_id)

    return _lark_cli_json_result(result.returncode, result.stdout, result.stderr, allow_empty_success=allow_empty_success)


def _lark_cli_json_result(returncode: int, stdout: str | None, stderr: str | None, *, allow_empty_success: bool) -> dict[str, Any]:
    stdout = (stdout or "").strip()
    stderr = (stderr or "").strip()
    raw = stdout or stderr
    parsed = _parse_json_object(raw)

    if returncode != 0:
        message = _auth_error_message(parsed) if parsed else raw
        raise ValueError(message or f"lark-cli exited with code {returncode}")

    if not raw and allow_empty_success:
        return {}
    if parsed is None:
        if allow_empty_success:
            return {}
        raise ValueError(raw or "lark-cli did not return JSON output.")
    return parsed


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _auth_error_message(data: dict[str, Any] | None) -> str | None:
    if not data:
        return None
    error = data.get("error")
    if isinstance(error, dict):
        for key in ("message", "hint", "type"):
            value = error.get(key)
            if value:
                return str(value)
    for key in ("message", "msg", "hint"):
        value = data.get(key)
        if value:
            return str(value)
    return None


def _read_manifest(root: Path) -> dict[str, Any] | None:
    path = root / LARK_CLI_MANIFEST_FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _is_lark_skill_name(name: object) -> bool:
    return isinstance(name, str) and len(name) <= 64 and _LARK_SKILL_NAME.fullmatch(name) is not None


def _manifest_skill_names(manifest: dict[str, Any] | None) -> set[str]:
    names = manifest.get("skills") if manifest else None
    if not isinstance(names, list) or not all(_is_lark_skill_name(name) for name in names):
        return set()
    return set(names)


def _list_lark_skills(cli: LarkCliProbe) -> set[str]:
    """Read the selected binary's embedded inventory without a user's credentials."""
    if not cli.available or not cli.path:
        raise ValueError("Cannot list skills without a working Lark CLI.")
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "PATHEXT", "TEMP", "TMP", "TMPDIR") if key in os.environ}
    env.update(LARKSUITE_CLI_NO_UPDATE_NOTIFIER="1", LARKSUITE_CLI_NO_SKILLS_NOTIFIER="1")
    try:
        with tempfile.TemporaryDirectory(prefix="lark-inventory-") as home:
            env.update(HOME=home, USERPROFILE=home, LARKSUITE_CLI_CONFIG_DIR=home, LARKSUITE_CLI_DATA_DIR=home)
            result = subprocess.run(
                [cli.path, "skills", "list"],
                check=True,
                capture_output=True,
                encoding=LARK_CLI_SUBPROCESS_ENCODING,
                timeout=15,
                env=env,
            )
        listing = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        raise ValueError("Could not read the Lark CLI skill list.") from None

    entries = listing.get("skills") if isinstance(listing, dict) else None
    if not isinstance(entries, list) or listing.get("ok") is not True or type(listing.get("count")) is not int or listing["count"] != len(entries):
        raise ValueError("Invalid Lark CLI skill list.")
    names = [entry.get("name") if isinstance(entry, dict) else None for entry in entries]
    if not all(_is_lark_skill_name(name) for name in names) or len(set(names)) != len(names) or "lark-shared" not in names:
        raise ValueError("Invalid or incomplete Lark CLI skill list.")
    return set(names)


def _enabled_lark_skill_names(user_id: str, config: AppConfig) -> set[str]:
    from deerflow.skills.storage import get_or_new_user_skill_storage

    try:
        storage = get_or_new_user_skill_storage(user_id, app_config=config)
        return {skill.name for skill in storage.load_skills(enabled_only=True) if skill.category == SkillCategory.INTEGRATION and skill.relative_path == Path(INTEGRATION_ID) / skill.name}
    except Exception:
        return set()


def _resolve_latest_lark_cli_version() -> str:
    """Resolve the newest published ``larksuite/cli`` release tag.

    Queries the official ``releases/latest`` API. Any failure (rate limit,
    offline, air-gapped, malformed payload) falls back to
    ``FALLBACK_LARK_CLI_VERSION`` so an install can still proceed with a known
    good version rather than aborting.
    """
    try:
        request = urllib.request.Request(
            LARK_CLI_LATEST_RELEASE_API,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "deer-flow"},
        )
        with urllib.request.urlopen(request, timeout=LARK_HTTP_TIMEOUT_SECONDS) as response:
            raw = response.read().decode("utf-8")
        data = json.loads(raw)
        tag = str(data.get("tag_name") or "").strip() if isinstance(data, dict) else ""
        version = _normalize_lark_cli_version_tag(tag)
        if version is not None:
            return version
    except Exception:  # noqa: BLE001 - version discovery is best-effort
        pass
    return FALLBACK_LARK_CLI_VERSION


def _cached_latest_lark_cli_version() -> str | None:
    """Best-effort latest version for status display, cached with a short TTL.

    Returns ``None`` on failure so the status endpoint never blocks the UI on a
    GitHub outage; the install path uses :func:`_resolve_latest_lark_cli_version`
    which has its own fallback.
    """
    now = time.monotonic()
    cached = getattr(_cached_latest_lark_cli_version, "_cache", None)
    if cached is not None and now - cached[0] < LARK_CLI_LATEST_VERSION_TTL_SECONDS:
        return cached[1]
    try:
        request = urllib.request.Request(
            LARK_CLI_LATEST_RELEASE_API,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "deer-flow"},
        )
        with urllib.request.urlopen(request, timeout=LARK_HTTP_TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode("utf-8"))
        tag = str(data.get("tag_name") or "").strip() if isinstance(data, dict) else ""
        version = _normalize_lark_cli_version_tag(tag)
    except Exception:  # noqa: BLE001 - status probe is best-effort
        version = None
    _cached_latest_lark_cli_version._cache = (now, version)  # type: ignore[attr-defined]
    return version


def _lark_archive_url(version: str) -> str:
    tag = _normalize_lark_cli_version_tag(version)
    if tag is None:
        raise ValueError(f"Invalid Lark CLI version tag: {version!r}")
    return f"https://codeload.github.com/{LARK_CLI_GITHUB_REPO}/zip/refs/tags/{tag}"


def _normalize_lark_cli_version_tag(value: str | None) -> str | None:
    tag = (value or "").strip()
    if not _VERSION_TAG_RE.fullmatch(tag):
        return None
    return tag if tag.startswith("v") else f"v{tag}"


def _download_lark_archive(version: str) -> Path:
    fd, archive_name = tempfile.mkstemp(prefix="lark-cli-skills-", suffix=".zip")
    os.close(fd)
    archive_path = Path(archive_name)
    url = _lark_archive_url(version)
    try:
        with urllib.request.urlopen(url, timeout=LARK_CLI_DOWNLOAD_TIMEOUT_SECONDS) as response:
            total = 0
            with archive_path.open("wb") as out:
                while chunk := response.read(1024 * 1024):
                    total += len(chunk)
                    if total > LARK_CLI_MAX_ARCHIVE_BYTES:
                        raise ValueError("Lark CLI source archive is too large.")
                    out.write(chunk)
    except ValueError:
        cleanup_failed_atomic_write(archive_path)
        raise
    except Exception as exc:  # noqa: BLE001 - network boundary
        cleanup_failed_atomic_write(archive_path)
        raise ValueError(f"Could not download the Lark skill pack ({version}) from GitHub. Check the Gateway's internet access, or pre-stage the archive via {LARK_CLI_SOURCE_ARCHIVE_ENV}.") from exc
    return archive_path


def _content_sha256(root: Path, skill_names: set[str]) -> str:
    """SHA-256 over effective installed skill contents (not archive bytes).

    The caller computes this after injecting DeerFlow's shared guidance, so the
    digest covers both official extracted files and the guidance users/agents
    actually read. It remains stable across GitHub re-packs of identical
    content. Paths and bytes are hashed in sorted order for determinism.
    """
    digest = hashlib.sha256()
    for skill_name in sorted(skill_names):
        skill_dir = root / skill_name
        if not skill_dir.is_dir():
            continue
        for file_path in sorted(p for p in skill_dir.rglob("*") if p.is_file()):
            rel = file_path.relative_to(root).as_posix()
            digest.update(rel.encode("utf-8"))
            digest.update(b"\0")
            digest.update(file_path.read_bytes())
            digest.update(b"\0")
    return digest.hexdigest()


def _infer_lark_archive_version(zf: zipfile.ZipFile) -> str | None:
    """Infer version from GitHub source archive roots such as ``cli-1.0.65/``.

    This keeps air-gapped / pre-staged archives from being mislabeled as the
    fallback version when the archive itself clearly identifies its release.
    """
    version = None
    for info in zf.infolist():
        normalized = posixpath.normpath(info.filename.replace("\\", "/"))
        parts = PurePosixPath(normalized).parts
        if not parts:
            continue
        match = re.fullmatch(r"cli-(\d+\.\d+\.\d+)", parts[0])
        if match:
            tag = f"v{match.group(1)}"
            if version and version != tag:
                raise ValueError("Lark CLI skill archive contains multiple release versions.")
            version = tag
    return version


def _stage_lark_skills(
    update: _LarkUpdate,
    archive_path: Path,
    *,
    version: str | None = None,
    expected: set[str] | None = None,
) -> tuple[tuple[str, ...], str, str]:
    if not archive_path.is_file():
        raise FileNotFoundError(f"Lark CLI skills archive not found: {archive_path}")
    staging_target = update.stage(lark_integration_root())
    with zipfile.ZipFile(archive_path, "r") as zf:
        tag = _infer_lark_archive_version(zf)
        if version and tag and version != tag:
            raise ValueError("Lark CLI skill archive version does not match the selected CLI.")
        archive_version = version or tag or FALLBACK_LARK_CLI_VERSION
        extracted = _extract_lark_skills(zf, staging_target)
    _validate_extracted_lark_skills(staging_target, extracted, expected)
    _append_deerflow_lark_shared_guidance(staging_target)
    content_sha = _content_sha256(staging_target, extracted)
    _write_manifest(staging_target, extracted, version=archive_version, content_sha256=content_sha)
    make_skill_tree_sandbox_readable(staging_target)

    return tuple(sorted(extracted)), content_sha, archive_version


def _extract_lark_skills(zf: zipfile.ZipFile, destination: Path) -> set[str]:
    extracted: set[str] = set()
    total_written = 0
    dest_root = destination.resolve()

    for info in zf.infolist():
        if info.is_dir():
            continue
        if is_unsafe_zip_member(info) or is_symlink_member(info):
            raise ValueError(f"Unsafe Lark CLI archive member: {info.filename!r}")

        skill_name, relative = _resolve_lark_skill_member(info.filename)
        if skill_name is None or relative is None:
            continue

        target = dest_root / skill_name / relative
        if not target.resolve().is_relative_to(dest_root):
            raise ValueError(f"Archive member escapes destination: {info.filename!r}")
        target.parent.mkdir(parents=True, exist_ok=True)

        if target.exists():
            raise ValueError("Duplicate Lark CLI skill archive member.")
        with zf.open(info) as src, target.open("xb") as out:
            first_chunk = True
            while chunk := src.read(65536):
                if first_chunk and is_executable_binary_prefix(chunk):
                    raise ValueError(f"Archive contains executable binary member: {info.filename!r}")
                first_chunk = False
                total_written += len(chunk)
                if total_written > LARK_CLI_MAX_EXTRACTED_BYTES:
                    raise ValueError("Lark CLI skills archive expands to too much data.")
                out.write(chunk)
        extracted.add(skill_name)

    return extracted


def _resolve_lark_skill_member(raw_name: str) -> tuple[str | None, Path | None]:
    normalized = posixpath.normpath(raw_name.replace("\\", "/"))
    if normalized in {"", "."} or normalized.startswith("../"):
        return None, None
    parts = PurePosixPath(normalized).parts

    # GitHub release ZIP, skills-only ZIP, or a pre-staged pack. Never pick up
    # nested tests/fixtures/skills/ trees from the source repository.
    if len(parts) >= 2 and parts[1] == "skills" and parts[0].startswith("cli-"):
        parts = parts[2:]
    elif parts and parts[0] == "skills":
        parts = parts[1:]
    if len(parts) < 2 or not _is_lark_skill_name(parts[0]):
        return None, None
    skill_name, rel_parts = parts[0], parts[1:]
    if any(part in {"", ".", ".."} for part in rel_parts):
        raise ValueError(f"Unsafe Lark skill archive member: {raw_name!r}")
    return skill_name, Path(*rel_parts)


def _validate_extracted_lark_skills(root: Path, extracted: set[str], expected: set[str] | None = None) -> None:
    if expected is not None and extracted - expected:
        raise ValueError("Lark CLI skill archive contains skills absent from the CLI inventory.")
    required = {"lark-shared"}.union(expected or ())
    for skill_name in sorted(extracted):
        skill_file = root / skill_name / SKILL_MD_FILE
        parsed = parse_skill_file(skill_file, SkillCategory.INTEGRATION, relative_path=Path(INTEGRATION_ID) / skill_name)
        if parsed is None:
            raise ValueError(f"Invalid Lark skill metadata: {skill_name}/{SKILL_MD_FILE}")
        if parsed.name != skill_name:
            raise ValueError(f"Lark skill directory {skill_name!r} declares name {parsed.name!r}")

        # Pre-staged archives can be installed offline, without a Gateway CLI.
        # Enforce the upstream skill dependency contract in both install modes.
        parts, _ = split_skill_markdown(skill_file.read_text(encoding="utf-8"))
        metadata = parts.metadata.get("metadata", {}) if parts else None
        requires = metadata.get("requires", {}) if isinstance(metadata, dict) else None
        dependencies = requires.get("skills", []) if isinstance(requires, dict) else None
        if not isinstance(dependencies, list) or not all(_is_lark_skill_name(name) for name in dependencies):
            raise ValueError(f"Invalid Lark skill dependencies: {skill_name}")
        required.update(dependencies)

    missing = sorted(required - extracted)
    if missing:
        raise ValueError(f"Lark CLI archive is missing required skills: {', '.join(missing)}")


def _append_deerflow_lark_shared_guidance(root: Path) -> None:
    skill_file = root / "lark-shared" / SKILL_MD_FILE
    content = skill_file.read_text(encoding="utf-8")
    if _DEERFLOW_LARK_SHARED_GUIDANCE_MARKER in content:
        return
    for legacy_marker in _DEERFLOW_LARK_SHARED_GUIDANCE_LEGACY_MARKERS:
        if legacy_marker in content:
            content = content.split(legacy_marker, maxsplit=1)[0].rstrip()
            break
    guidance = f"""

{_DEERFLOW_LARK_SHARED_GUIDANCE_MARKER}

## DeerFlow 授权入口

在 DeerFlow 中，如果 `lark-cli auth status` 或业务命令提示未配置、未登录、token 过期或缺少用户授权：

1. 不要要求用户在终端执行 `lark-cli config init`、`lark-cli auth login` 或 `lark-cli auth login --device-code`。
2. 回复用户这个可点击链接：[打开飞书授权设置](/workspace/capabilities?tab=plugins&plugin=lark)。
3. 告诉用户在 **Capability Center → Plugins → Lark / Feishu** 点击“连接飞书”，在浏览器里完成授权后再回来继续当前任务。
4. 如果错误中包含缺失的 `scope`、`permission_violations` 或建议的 `--domain`，告诉用户在该设置页选择对应权限域（例如日历选择 Calendar），或把具体 scope 填入“Exact OAuth scope / 具体 OAuth scope”后重新授权。

只有在用户明确说明已经完成授权后，才继续调用具体的 `lark-cli` 业务命令。
"""
    _publish_bytes_atomically(skill_file, (content.rstrip() + guidance + "\n").encode("utf-8"))


def _write_manifest(root: Path, installed_skills: set[str], *, version: str | None, content_sha256: str) -> None:
    resolved_version = version or FALLBACK_LARK_CLI_VERSION
    manifest = {
        "provider": INTEGRATION_ID,
        "version": resolved_version,
        "source": _lark_archive_url(resolved_version),
        "content_sha256": content_sha256,
        "installed_at": datetime.now(UTC).isoformat(),
        "skills": sorted(installed_skills),
    }
    _publish_bytes_atomically(
        root / LARK_CLI_MANIFEST_FILE,
        (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
