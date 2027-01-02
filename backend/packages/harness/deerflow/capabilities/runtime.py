"""Stable installation references and agent tool selection, not an authorization system."""

from collections.abc import Mapping
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.tools.mcp_metadata import get_mcp_source, is_mcp_tool


def installation_id(server_name: str, server: Mapping[str, Any], *, personal_owner_id: str | None = None) -> str:
    metadata = server.get("capability")
    if isinstance(metadata, dict) and isinstance(metadata.get("id"), str) and metadata["id"]:
        return metadata["id"]
    # Existing configs are adopted without rewriting them during a GET.
    # Keep the deployment fallback stable and qualify personal connections
    # by owner so the same saved name does not collide across catalogs.
    seed = f"deerflow:mcp:{server_name}" if personal_owner_id is None else f"deerflow:personal-mcp:{personal_owner_id}:{server_name}"
    return str(uuid5(NAMESPACE_URL, seed))


def ambiguous_installation_ids(servers: Mapping[str, Mapping[str, Any]], *, personal_owner_id: str | None = None) -> set[str]:
    """Count disabled entries too: enabling one must never widen another selection."""
    seen: set[str] = set()
    ambiguous: set[str] = set()
    for name, server in servers.items():
        identity = installation_id(name, server, personal_owner_id=personal_owner_id)
        if identity in seen:
            ambiguous.add(identity)
        seen.add(identity)
    return ambiguous


def combined_mcp_config(deployment: ExtensionsConfig, personal: ExtensionsConfig) -> ExtensionsConfig:
    """Deployment names retain precedence over conflicting personal runtime names."""
    return deployment.model_copy(update={"mcp_servers": {**personal.mcp_servers, **deployment.mcp_servers}})


def selected_mcp_server_names(selected: list[str], config: ExtensionsConfig) -> set[str]:
    ambiguous = ambiguous_installation_ids({name: server.model_dump() for name, server in config.mcp_servers.items()})
    wanted = set(selected) - ambiguous
    return {name for name, server in config.get_enabled_mcp_servers().items() if installation_id(name, server.model_dump()) in wanted}


def filter_mcp_plugins(tools: list[Any], selected: list[str] | None, config: ExtensionsConfig) -> list[Any]:
    if selected is None:
        return tools
    return filter_mcp_server_names(tools, selected_mcp_server_names(selected, config))


def filter_mcp_server_names(tools: list[Any], servers: set[str] | frozenset[str]) -> list[Any]:
    return [tool for tool in tools if not is_mcp_tool(tool) or (get_mcp_source(tool) or {}).get("server_name") in servers]
