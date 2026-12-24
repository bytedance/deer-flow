"""Symlink-safe temp directory for stdio MCP subprocesses.

A mounted sandbox owns the thread workspace, so it can replace ``.mcp`` or
``.mcp/tmp`` with a symlink to a host directory. The Gateway creates and
chmods that directory and exports it to the stdio MCP subprocess as
``TMPDIR``/``TMP``/``TEMP``. This module prepares both levels without following
a link: with ``dir_fd`` support every component is created and opened relative
to the previous directory descriptor (and chmodded through the opened
descriptor); hosts without ``dir_fd`` (Windows) refuse links and junctions by
path before touching anything below them. A missing, non-directory or linked
level fails closed instead of redirecting the operation.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

from deerflow.constants import MCP_TMP_SUBDIR

_STDIO_TMP_PARTS = Path(MCP_TMP_SUBDIR).parts

# A POSIX host that supports ``dir_fd`` creates and opens each level relative
# to the previous descriptor, then chmods through the held descriptor.
_DIR_FD_SUPPORTED = os.name == "posix" and {os.open, os.mkdir} <= os.supports_dir_fd
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# O_PATH (Linux) and O_SEARCH (macOS) open a directory for lookups only, so
# search permission suffices for intermediate levels, as for path traversal;
# O_RDONLY would also require read (list) permission on e.g. a 0300 ``.mcp``.
_LOOKUP_DIR_FLAGS = (getattr(os, "O_PATH", 0) or getattr(os, "O_SEARCH", 0) or os.O_RDONLY) | _O_DIRECTORY | _O_CLOEXEC
# The final level is chmodded through its descriptor, which O_PATH cannot do.
_FINAL_DIR_FLAGS = os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC


def _refuse_link(path: Path) -> None:
    if os.path.islink(path) or os.path.isjunction(path):
        raise OSError(errno.ELOOP, "Refusing to use a link for the stdio MCP temp directory", str(path))


def _ensure_no_follow_by_path(work_dir: Path) -> Path:
    """Create ``work_dir/.mcp/tmp`` checking each level for links by path.

    Windows has no ``dir_fd`` support, so this leaves a check-to-use window;
    the containment check in :func:`ensure_stdio_tmp_dir` still runs after.
    """
    current = work_dir
    for part in _STDIO_TMP_PARTS:
        current = current / part
        _refuse_link(current)
        try:
            os.mkdir(current, 0o700)
        except FileExistsError:
            pass
        _refuse_link(current)
        if not current.is_dir():
            raise NotADirectoryError(errno.ENOTDIR, "Stdio MCP temp directory path is not a directory", str(current))
    os.chmod(current, 0o700)
    return current


def _ensure_no_follow_by_fd(work_dir: Path) -> Path:
    """Create ``work_dir/.mcp/tmp`` relative to held directory descriptors."""
    parent_fd = os.open(work_dir, _LOOKUP_DIR_FLAGS)
    try:
        fd = parent_fd
        owned = False
        last_index = len(_STDIO_TMP_PARTS) - 1
        for index, part in enumerate(_STDIO_TMP_PARTS):
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            flags = _FINAL_DIR_FLAGS if index == last_index else _LOOKUP_DIR_FLAGS
            child_fd = os.open(part, flags | _O_NOFOLLOW, dir_fd=fd)
            if owned:
                os.close(fd)
            fd = child_fd
            owned = True
        os.fchmod(fd, 0o700)
    finally:
        if owned:
            os.close(fd)
        os.close(parent_fd)
    return work_dir.joinpath(*_STDIO_TMP_PARTS)


def ensure_stdio_tmp_dir(work_dir: Path) -> Path:
    """Return the per-thread stdio MCP temp directory, created without links.

    Raises ``OSError`` when a level is a symlink/junction, not a directory, or
    cannot be created or chmodded. Callers must not export the returned path
    (or fall back to another directory) after this raises.
    """
    work_dir = Path(work_dir)
    if _DIR_FD_SUPPORTED:
        tmp_dir = _ensure_no_follow_by_fd(work_dir)
    else:
        tmp_dir = _ensure_no_follow_by_path(work_dir)
    resolved_work_dir = work_dir.resolve()
    resolved_tmp_dir = tmp_dir.resolve()
    if not resolved_tmp_dir.is_relative_to(resolved_work_dir):
        raise OSError(errno.ELOOP, "Stdio MCP temp directory resolves outside the thread workspace", str(tmp_dir))
    return tmp_dir
