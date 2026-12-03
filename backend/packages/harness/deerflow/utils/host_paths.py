"""Portability checks for host-visible path segments."""

from __future__ import annotations

import os
import re
from pathlib import Path
from unicodedata import normalize

# Unicode 12.1 Default_Ignorable_Code_Point, used by ext4's UTF-8 casefold.
# https://www.unicode.org/Public/12.1.0/ucd/DerivedCoreProperties.txt
_DEFAULT_IGNORABLE_CODE_POINTS = re.compile(
    r"[\u00ad\u034f\u061c\u115f-\u1160\u17b4-\u17b5\u180b-\u180e"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff"
    r"\uffa0\ufff0-\ufff8\U0001bca0-\U0001bca3\U0001d173-\U0001d17a"
    r"\U000e0000-\U000e0fff]"
)


def path_component_length(name: str) -> int:
    """Measure a filename component in Windows UTF-16 units or POSIX bytes."""
    if os.name == "nt":
        return len(name.encode("utf-16-le", "surrogatepass")) // 2
    return len(os.fsencode(name))


def path_component_limit(directory: Path) -> int:
    """Read the containing volume's filename component limit."""
    if os.name != "nt":
        limit = os.pathconf(directory, "PC_NAME_MAX")
        return limit if limit > 0 else 255

    import ctypes
    from ctypes import wintypes

    root = ctypes.create_unicode_buffer(32768)
    limit = wintypes.DWORD()
    kernel = ctypes.windll.kernel32
    if not kernel.GetVolumePathNameW(str(directory), root, len(root)):
        raise ctypes.WinError()
    if not kernel.GetVolumeInformationW(root, None, 0, None, ctypes.byref(limit), None, None, 0):
        raise ctypes.WinError()
    return limit.value


def normalized_filename(path: Path) -> str:
    """Fold path spellings used to derive names for coordination files."""
    name = path.name
    if os.name == "nt" and not str(path).startswith(("\\\\?\\", "\\\\.\\")):
        # Ordinary Win32 paths ignore a trailing period or space.
        name = name.rstrip(" .")
    name = _DEFAULT_IGNORABLE_CODE_POINTS.sub("", name)
    return normalize("NFC", normalize("NFD", name).casefold())


def extended_length_path(path: Path) -> Path:
    """Use Windows' extended namespace for local filesystem access.

    Prefix before appending children: even a short root can contain a long
    document filename. Normalize ordinary paths before adding the prefix;
    extended paths bypass Win32's ordinary path normalization. This is lexical
    only: callers must still resolve symlinks and enforce their own confinement.
    Existing extended/device namespaces (including named pipes) are returned
    unchanged, without normalizing their segments.
    POSIX paths are unchanged. Do not use this spelling for Docker mount sources
    or persisted relative paths.
    """
    if os.name != "nt":
        return path
    if str(path).startswith(("\\\\?\\", "\\\\.\\")):
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith("\\\\"):
        # Win32 only accepts \\?\UNC\server\share\...; a share-less UNC root
        # (\\server, \\server\, or a bare \) is not a valid device path, so
        # keep its ordinary spelling instead of forging an invalid one.
        server, separator, share = absolute[2:].partition("\\")
        if server and separator and share:
            return Path("\\\\?\\UNC\\" + absolute[2:])
        return Path(absolute)
    return Path("\\\\?\\" + absolute)


# Windows also treats the ISO-8859-1 superscript digits ¹, ² and ³ as device numbers.
# https://learn.microsoft.com/en-us/windows/win32/fileio/naming-a-file
# CONIN$ and CONOUT$ open the console input and output buffers, not ordinary files.
# https://learn.microsoft.com/en-us/windows/console/console-handles
_WINDOWS_RESERVED_NAMES = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {f"COM{i}" for i in "123456789¹²³"} | {f"LPT{i}" for i in "123456789¹²³"})


def windows_incompatible_segment(segment: str) -> str | None:
    """Return a reason when *segment* is unsafe to create as a host path component.

    Reserved device names and trailing dots or spaces are rejected on every
    platform when a name is created: uploads, new custom-skill support files,
    and sandbox writes of a path that is not already stored. Reads, deletes of
    an existing support file, and access to a path that already exists on the
    host do not use this check. Those names alias devices or are silently
    stripped on Windows.

    ``.`` and ``..`` are ignored here; callers already reject traversal.
    Do not reject colons, quotes, or control characters here.
    """
    if segment in {"", ".", ".."}:
        return None
    if segment.endswith((" ", ".")):
        return "trailing dot or space"
    # Windows ignores ASCII spaces before a device name's extension (NUL .txt).
    # Trim only for comparison; ordinary filenames must retain their spaces.
    stem = segment.split(".", 1)[0].rstrip(" ")
    if stem.upper() in _WINDOWS_RESERVED_NAMES:
        return "reserved Windows device name"
    return None
