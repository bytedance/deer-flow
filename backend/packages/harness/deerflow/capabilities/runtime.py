"""Stable installation references and agent tool selection, not an authorization system."""

from collections import Counter
from collections.abc import Mapping
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.tools.mcp_metadata import get_mcp_source, is_mcp_tool


def installation_id(server_name: str, server: Mapping[str, Any]) -> str:
    metadata = server.get("capability")
    if isinstance(metadata, dict) and isinstance(metadata.get("id"), str) and metadata["id"]:
        return metadata["id"]
    # Existing configs are adopted without rewriting them during a GET. Names
    # are existing immutable runtime keys; future saves retain this identity.
    return str(uuid5(NAMESPACE_URL, f"deerflow:mcp:{server_name}"))


def _installation_ids(server_name: str, server: Mapping[str, Any], legacy_id: str | None) -> set[str]:
    ids = {installation_id(server_name, server)}
    if legacy_id is not None:
        ids.add(installation_id(server_name, {"capability": {"id": legacy_id}}))
    return ids


def deployment_installation_aliases(servers: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """Resolve old deployment IDs for collision checks on raw catalog entries."""
    aliases = {}
    for name, server in servers.items():
        metadata = server.get("capability")
        identity = metadata.get("id") if isinstance(metadata, dict) else None
        if isinstance(identity, str) and identity.startswith("$"):
            aliases[name] = ExtensionsConfig.resolve_env_variables(identity)
    return aliases


def ambiguous_installation_ids(servers: Mapping[str, Mapping[str, Any]], *, legacy_ids: Mapping[str, str] | None = None) -> set[str]:
    """Count disabled entries too: enabling one must never widen another selection."""
    seen: set[str] = set()
    ambiguous: set[str] = set()
    for name, server in servers.items():
        identities = _installation_ids(name, server, legacy_ids.get(name) if legacy_ids else None)
        ambiguous.update(seen & identities)
        seen.update(identities)
    return ambiguous


def unambiguous_mcp_installation_ids(config: ExtensionsConfig, *, canonical_only: bool = False) -> dict[str, set[str]]:
    """IDs by server, checking ambiguity against legacy aliases and disabled entries."""
    personal_catalog_ids = {name: identity for name, server in config.mcp_servers.items() if (identity := server.personal_catalog_id) is not None}
    personal_id_counts = Counter(personal_catalog_ids.values())
    if canonical_only and personal_catalog_ids.keys() == config.mcp_servers.keys():
        # The managed personal binding uses only the owner's public catalog.
        # In that namespace a derived ID and an explicit ID have equal weight.
        return {name: {identity} if personal_id_counts[identity] == 1 else set() for name, identity in personal_catalog_ids.items()}

    servers = {name: server.model_dump() for name, server in config.mcp_servers.items()}
    legacy_ids = {name: server.legacy_installation_id for name, server in config.mcp_servers.items() if server.legacy_installation_id is not None}
    ambiguous = ambiguous_installation_ids(servers, legacy_ids=legacy_ids)
    ids = {name: _installation_ids(name, server, None if canonical_only else legacy_ids.get(name)) - ambiguous for name, server in servers.items()}
    if personal_catalog_ids:
        # An ID duplicated in the personal catalog cannot select either
        # personal entry. Keep distinct legacy runtime IDs usable.
        personal_ambiguities = {identity for identity, count in personal_id_counts.items() if count > 1}
        for name in personal_catalog_ids:
            ids[name].difference_update(personal_ambiguities)
        # Preserve existing deployment bindings when a personal ID derived
        # from a display name also exists in the deployment runtime.
        claimed = set().union(ambiguous, legacy_ids.values(), *ids.values())
        for name, identity in personal_catalog_ids.items():
            if identity not in claimed and identity not in personal_ambiguities:
                ids[name].add(identity)
    return ids


def selected_mcp_server_names(selected: list[str], config: ExtensionsConfig, *, canonical_only: bool = False) -> set[str]:
    ids = unambiguous_mcp_installation_ids(config, canonical_only=canonical_only)
    wanted = set(selected)
    return {name for name in config.get_enabled_mcp_servers() if ids[name] & wanted}


def filter_mcp_plugins(tools: list[Any], selected: list[str] | None, config: ExtensionsConfig, *, canonical_only: bool = False) -> list[Any]:
    if selected is None:
        return tools
    servers = selected_mcp_server_names(selected, config, canonical_only=canonical_only)
    return [tool for tool in tools if not is_mcp_tool(tool) or (get_mcp_source(tool) or {}).get("server_name") in servers]
