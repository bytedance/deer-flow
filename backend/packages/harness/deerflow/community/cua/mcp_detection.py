"""Detection helpers for raw ``cua-driver mcp`` server configurations."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import PurePosixPath
from urllib.parse import urlsplit

_RUNNER_COMMANDS = frozenset({"uvx", "uv", "npx", "pipx", "bunx"})
_DIRECT_COMMANDS = frozenset({"cua-driver", "cua-driver.exe"})
_PACKAGE_EXACT = frozenset({"cua-driver", "cua_driver", "@trycua/cua-driver"})
_PACKAGE_PREFIXES = ("cua-driver@", "cua-driver==", "@trycua/cua-driver@")


def _command_basename(command: str | None) -> str:
    if not command or not command.strip():
        return ""
    normalized = command.strip().replace("\\", "/")
    return PurePosixPath(normalized).name.lower()


def _matches_runner_package(arg: str) -> bool:
    return arg in _PACKAGE_EXACT or any(arg.startswith(prefix) for prefix in _PACKAGE_PREFIXES)


def is_raw_cua_driver_mcp(*, command: str | None, args: Sequence[str], url: str | None) -> bool:
    """Return True when an MCP server configuration directly launches raw cua-driver or cua-spacesd."""
    arg_list = [arg for arg in args if isinstance(arg, str)]
    base = _command_basename(command)

    if base in _DIRECT_COMMANDS and "mcp" in arg_list:
        return True

    if base in _RUNNER_COMMANDS and "mcp" in arg_list and any(_matches_runner_package(arg) for arg in arg_list):
        return True

    if base.startswith("python") and "mcp" in arg_list:
        for index in range(len(arg_list) - 1):
            if arg_list[index] == "-m" and arg_list[index + 1] == "cua_driver":
                return True

    if url and isinstance(url, str) and url.strip():
        parsed = urlsplit(url.strip())
        try:
            port = parsed.port
        except ValueError:
            port = None
        if port == 3211 and parsed.path.rstrip("/") == "/mcp":
            return True

    return False
