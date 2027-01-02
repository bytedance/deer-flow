import errno
import os
from collections.abc import Callable
from pathlib import Path

from deerflow.sandbox.search import ignore_rules_for, is_symlink_loop_error, resolve_path_strict

_DISAPPEARANCE_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, getattr(errno, "ESTALE", errno.ENOENT)})
_MAX_SYMLINK_HOPS = 16


def _is_external_path(raw_path: str | bytes, *, is_within_root: Callable[[Path], bool]) -> bool:
    path = Path(os.path.normpath(os.fsdecode(raw_path)))
    return path.is_absolute() and not is_within_root(path)


def _symlink_target_escapes_root(link: Path, *, is_within_root: Callable[[Path], bool]) -> bool:
    current = link
    seen: set[Path] = set()
    for _ in range(_MAX_SYMLINK_HOPS):
        if current in seen:
            return False
        seen.add(current)
        try:
            target = os.readlink(current)
        except OSError:
            return False
        resolved = Path(os.path.normpath(target if os.path.isabs(target) else os.path.join(str(current.parent), target)))
        if not is_within_root(resolved):
            return True
        current = resolved
    return False


def _is_skippable_entry_error(
    error: OSError,
    *,
    item: Path,
    is_symlink: bool,
    is_within_root: Callable[[Path], bool],
) -> bool:
    if is_symlink_loop_error(error) or error.errno in _DISAPPEARANCE_ERRNOS:
        return True
    if not is_symlink:
        return False
    # External symlinks are never included in the listing, and _remap_oserror
    # has no mount mapping for host paths outside root_path, so skip any
    # resolution failure on an external target instead of aborting or leaking
    # the host parent path.
    if error.filename is not None and _is_external_path(error.filename, is_within_root=is_within_root):
        return True
    if error.filename2 is not None and _is_external_path(error.filename2, is_within_root=is_within_root):
        return True
    if error.filename is None and _symlink_target_escapes_root(item, is_within_root=is_within_root):
        return True
    return False


def list_dir(path: str, max_depth: int = 2, *, user_data: bool = False) -> list[str]:
    """
    List files and directories up to max_depth levels deep.

    Args:
        path: The root directory path to list.
        max_depth: Maximum depth to traverse (default: 2).
                   1 = only direct children, 2 = children + grandchildren, etc.
        user_data: The path belongs to the user's own files, which the ignore
                   rules must not hide outside a checkout either.

    Returns:
        A list of absolute paths for files and directories, excluding repository
        noise and, inside a git checkout, data-looking names such as ``*.log``.
        An existing empty directory returns an empty list.

    Raises:
        FileNotFoundError: If ``path`` does not exist or is not a directory.
        PermissionError: If a directory cannot be listed because of access
            permissions. Callers must not treat this as an empty listing.
    """
    result: list[str] = []
    root_path = resolve_path_strict(Path(path))
    rules = ignore_rules_for(root_path, user_data=user_data)

    if not root_path.is_dir():
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)

    def _is_within_root(candidate: Path) -> bool:
        try:
            candidate.relative_to(root_path)
            return True
        except ValueError:
            return False

    def _traverse(current_path: Path, current_depth: int) -> None:
        """Recursively traverse directories up to max_depth."""
        if current_depth > max_depth:
            return

        for item in current_path.iterdir():
            if rules.should_ignore(item.name):
                continue

            if item.is_symlink():
                try:
                    item_resolved = resolve_path_strict(item)
                    if not _is_within_root(item_resolved):
                        continue
                except OSError as exc:
                    if _is_skippable_entry_error(exc, item=item, is_symlink=True, is_within_root=_is_within_root):
                        continue
                    raise
                post_fix = "/" if item_resolved.is_dir() else ""
                result.append(str(item_resolved) + post_fix)
                continue

            try:
                item_resolved = resolve_path_strict(item)
            except OSError as exc:
                if _is_skippable_entry_error(exc, item=item, is_symlink=False, is_within_root=_is_within_root):
                    continue
                raise
            if not _is_within_root(item_resolved):
                continue

            post_fix = "/" if item.is_dir() else ""
            result.append(str(item_resolved) + post_fix)

            # Recurse into subdirectories if not at max depth
            if item.is_dir() and current_depth < max_depth:
                _traverse(item, current_depth + 1)

    _traverse(root_path, 1)

    return sorted(result)
