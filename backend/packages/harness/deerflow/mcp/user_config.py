"""Persistent personal MCP connections, separate from deployment configuration."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from deerflow.config.extensions_config import ExtensionsConfig, read_raw_extensions_config
from deerflow.config.paths import get_paths

PERSONAL_SERVER_PREFIX = "personal_"
_FileSignature = tuple[int, int, int, int, int] | None


class McpDiscoveryStatus(TypedDict, total=False):
    """Catalog inputs captured during embedded graph assembly."""

    complete: bool
    personal_servers: tuple[str, ...]
    selected_deployment: frozenset[str]


@dataclass(frozen=True)
class PersonalMcpConfigSnapshot:
    path: Path
    signature: _FileSignature
    config: ExtensionsConfig


def user_mcp_config_path(user_id: str) -> Path:
    """Use the same validated user root as skills and account integrations."""
    return get_paths().user_dir(user_id) / "integrations" / "mcp.json"


def read_user_mcp_config(user_id: str) -> dict[str, Any]:
    path = user_mcp_config_path(user_id)
    if not path.exists():
        return {"mcpServers": {}}
    return read_raw_extensions_config(path)


def personal_server_name(user_id: str, name: str, configuration: dict[str, Any]) -> str:
    """Bind runtime sessions and durable tasks to one owner and config revision.

    Display names remain local to each user's file. Never let a same-named
    personal connection replace a deployment connection or another user's tools.
    """
    identity = json.dumps([user_id, name, configuration], sort_keys=True)
    return PERSONAL_SERVER_PREFIX + hashlib.sha256(identity.encode()).hexdigest()[:32]


def personal_server_name_variants(user_id: str, name: str, configuration: dict[str, Any]) -> set[str]:
    """Runtime names one saved connection takes as stored and with ``enabled`` toggled either way.

    Toggling a connection off and on again restores its earlier runtime name,
    so state keyed by that name (stored OAuth tokens) must survive the toggle.
    """
    return {personal_server_name(user_id, name, variant) for variant in (configuration, {**configuration, "enabled": True}, {**configuration, "enabled": False})}


def load_user_mcp_config(user_id: str) -> ExtensionsConfig:
    """Read literal user values; personal files cannot resolve host $ENV secrets."""
    raw = read_user_mcp_config(user_id)
    servers = {}
    for name, definition in raw.get("mcpServers", {}).items():
        runtime_name = personal_server_name(user_id, name, definition)
        servers[runtime_name] = {**definition, "tool_name_prefix": True}
    config = ExtensionsConfig.model_validate({"mcpServers": servers})
    if any(server.agent_auth or server.uses_browser_oauth for server in config.mcp_servers.values()):
        raise ValueError("agent_auth and user_oauth are available only for deployment MCP servers")
    return config


def selected_personal_config(config: ExtensionsConfig, names: Collection[str]) -> ExtensionsConfig:
    """Keep declaration order in both discovery and the cached catalog comparison."""
    return config.model_copy(update={"mcp_servers": {name: server for name, server in config.mcp_servers.items() if name in names}})


def _file_signature(path: Path) -> _FileSignature:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    # Include file identity and ctime: atomic replacement can preserve size and
    # mtime, while an in-place edit can preserve the inode.
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def load_user_mcp_config_if_changed(user_id: str, cached: PersonalMcpConfigSnapshot | None = None) -> PersonalMcpConfigSnapshot:
    """Reuse validated config while the owner's on-disk file is unchanged."""
    path = user_mcp_config_path(user_id)
    for _ in range(3):
        signature = _file_signature(path)
        if cached is not None and cached.path == path and cached.signature == signature:
            return cached
        config = load_user_mcp_config(user_id)
        if _file_signature(path) == signature:
            return PersonalMcpConfigSnapshot(path, signature, config)
    raise RuntimeError("Personal MCP configuration changed during loading; retry the call")
