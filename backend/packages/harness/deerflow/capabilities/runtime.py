"""Stable installation references and agent tool selection, not an authorization system."""

import json
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid5

from deerflow.config.extensions_config import ExtensionsConfig, validate_raw_extensions_config
from deerflow.config.file_signature import ConfigSignature, read_config_with_signature
from deerflow.tools.mcp_metadata import get_mcp_source, is_mcp_tool

if TYPE_CHECKING:
    from deerflow.mcp.user_config import PersonalMcpConfigRevision


# Populated only by Lead tool assembly. Runtime metadata cannot supply this
# connection provenance, and nested callers still verify the current catalog.
inherited_deployment_scope: ContextVar[tuple[str, Mapping[str, str]] | None] = ContextVar("inherited_deployment_mcp_scope", default=None)


def installation_id(server_name: str, server: Mapping[str, Any]) -> str:
    metadata = server.get("capability")
    if isinstance(metadata, dict) and isinstance(metadata.get("id"), str) and metadata["id"]:
        return metadata["id"]
    # Existing configs are adopted without rewriting them during a GET. Names
    # are existing immutable runtime keys; future saves retain this identity.
    return str(uuid5(NAMESPACE_URL, f"deerflow:mcp:{server_name}"))


def ambiguous_installation_ids(servers: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """Count disabled entries too: enabling one must never widen another selection."""
    seen: set[str] = set()
    ambiguous: set[str] = set()
    for name, server in servers.items():
        identity = installation_id(name, server)
        if identity in seen:
            ambiguous.add(identity)
        seen.add(identity)
    return ambiguous


def selected_mcp_server_names(selected: list[str], config: ExtensionsConfig) -> set[str]:
    ambiguous = ambiguous_installation_ids({name: server.model_dump() for name, server in config.mcp_servers.items()})
    wanted = set(selected) - ambiguous
    return {name for name, server in config.get_enabled_mcp_servers().items() if installation_id(name, server.model_dump()) in wanted}


def filter_mcp_plugins(tools: list[Any], selected: list[str] | None, config: ExtensionsConfig) -> list[Any]:
    if selected is None:
        return tools
    servers = selected_mcp_server_names(selected, config)
    return [tool for tool in tools if not is_mcp_tool(tool) or (get_mcp_source(tool) or {}).get("server_name") in servers]


@dataclass(frozen=True)
class McpCatalog:
    deployment: ExtensionsConfig = field(repr=False)
    deployment_source: tuple[Path | None, ConfigSignature | None] | None = field(repr=False)
    deployment_env: tuple[tuple[str, str | None], ...] = field(repr=False)
    personal: ExtensionsConfig = field(repr=False)
    personal_revision: "PersonalMcpConfigRevision | None" = field(repr=False)
    personal_available: bool
    # Only unique, enabled IDs, including the domain in which they were found.
    installations: dict[str, tuple[str, str]]

    # Historical worker snapshots used the generated personal runtime name.
    legacy_installations: dict[str, tuple[str, str]] = field(repr=False)
    scoped_installations: dict[tuple[str, str], tuple[str, str]]
    scoped_legacy_installations: dict[tuple[str, str], tuple[str, str]] = field(repr=False)
    stable_ids: dict[tuple[str, str], str]

    @classmethod
    def load(cls, owner: str | None, *, allow_unavailable_deployment: bool = False, allow_unavailable_personal: bool = False) -> "McpCatalog":
        from deerflow.mcp.user_config import load_user_mcp_catalog

        # Config values may expand $ENV, but installation identity matches the
        # literal Capability Center reference. Derive both from the same read.
        deployment_source = None
        env: dict[str, str | None] = {}
        deployment_available = personal_available = True
        try:
            path = ExtensionsConfig.resolve_config_path()
            raw = {}
            if path is None:
                deployment_source = (None, None)
            else:
                data, signature = read_config_with_signature(path)
                deployment_source = (path, signature)
                raw = json.loads(data.decode("utf-8-sig"))
                if not isinstance(raw, dict):
                    raise ValueError("Extensions configuration must be a JSON object")
            deployment = validate_raw_extensions_config(raw, resolved_env=env)
        except (OSError, ValueError):
            if not allow_unavailable_deployment:
                raise
            deployment_available = False
            raw, deployment = {}, ExtensionsConfig()
        deployment_configs = raw.get("mcpServers", raw.get("mcp_servers", {}))
        try:
            personal, personal_ids, personal_revision = load_user_mcp_catalog(owner) if owner else (ExtensionsConfig(), {}, None)
        except (OSError, ValueError):
            if not allow_unavailable_personal:
                raise
            personal_available = False
            personal, personal_ids, personal_revision = ExtensionsConfig(), {}, None
        stable_ids = {}
        modern = {}
        legacy = {}
        scoped = {}
        scoped_legacy = {}
        for domain, config, identities in (("deployment", deployment, {name: installation_id(name, server) for name, server in deployment_configs.items()}), ("personal", personal, personal_ids)):
            for name, server in config.mcp_servers.items():
                target = (domain, name)
                key = identities[name]
                stable_ids[target] = key
                # Explicit personal IDs prove their catalog, but not whether
                # the deployment currently reserves their generated name.
                shadowed = domain == "personal" and (not deployment_available or name in deployment.mcp_servers)
                available = server.enabled and not server.uses_browser_oauth and not shadowed
                alias = installation_id(name, server.model_dump())
                for index, reference in ((modern, key), (legacy, alias), (scoped, (domain, key)), (scoped_legacy, (domain, alias))):
                    # The original Lead removed shadowed runtimes before
                    # resolving legacy IDs. Still count every disabled entry.
                    # A durable alias must remain unique even if a sibling
                    # later becomes visible. Only the live historic lookup
                    # follows the Lead's deployment-shadowing rule.
                    if not shadowed or index is not legacy:
                        index[reference] = target if reference not in index and available else None
        return cls(
            deployment,
            deployment_source,
            tuple(env.items()),
            personal,
            personal_revision,
            personal_available,
            {key: target for key, target in modern.items() if target is not None} if deployment_available and personal_available else {},
            {key: target for key, target in legacy.items() if target is not None} if deployment_available and personal_available else {},
            {key: target for key, target in scoped.items() if target is not None},
            {key: target for key, target in scoped_legacy.items() if target is not None},
            stable_ids,
        )

    def resolve(self, ids: list[str], owner: str | None, personal_owners: dict[str, str] | None, *, legacy_ids: bool, yaml_refs: bool = False, scoped_snapshot: bool = False) -> dict[str, tuple[str, str]]:
        result = {}
        inherited = inherited_deployment_scope.get()
        witnessed = inherited[1] if legacy_ids and not self.personal_available and inherited is not None and inherited[0] == owner else {}
        literal_ids = set(self.stable_ids.values()) if yaml_refs and not scoped_snapshot else set()
        for key in ids:
            if legacy_ids:
                target = self.legacy_installations.get(key)
                if target is None and key in witnessed:
                    deployment = self.scoped_legacy_installations.get(("deployment", key))
                    if deployment == ("deployment", witnessed[key]):
                        target = deployment
            elif personal_owners is not None:
                domain = "personal" if key in personal_owners else "deployment"
                target = self.scoped_installations.get((domain, key))
            elif yaml_refs and key in literal_ids:
                # A disabled or ambiguous literal cannot fall through to a
                # different installation with the same qualified spelling.
                target = self.installations.get(key)
            elif yaml_refs:
                domain, separator, value = key.partition(":")
                if scoped_snapshot and separator and domain in ("legacy-deployment", "legacy-personal"):
                    target = self.scoped_legacy_installations.get((domain.removeprefix("legacy-"), value))
                elif separator and domain in ("deployment", "personal"):
                    target = self.scoped_installations.get((domain, value))
                else:
                    target = self.installations.get(key)
            else:
                target = self.installations.get(key)
            if target is None:
                continue
            if target[0] == "personal" and (owner is None or (personal_owners is not None and personal_owners.get(key) != owner)):
                continue
            result[key] = target
        return result

    def selected_names(self, ids: list[str], owner: str | None, personal_owners: dict[str, str] | None, *, legacy_ids: bool, yaml_refs: bool = False, scoped_snapshot: bool = False) -> tuple[set[str], set[str]]:
        deployment, personal = set(), set()
        for domain, name in self.resolve(ids, owner, personal_owners, legacy_ids=legacy_ids, yaml_refs=yaml_refs, scoped_snapshot=scoped_snapshot).values():
            target = personal if domain == "personal" else deployment
            target.add(name)
        return deployment, personal


def load_selection_catalog(ids: list[str], owner: str | None, personal_owners: dict[str, str] | None, *, legacy_ids: bool, scoped_snapshot: bool = False) -> McpCatalog:
    """Load the catalogs a selection can reference, with one identity scheme."""
    yaml_refs = not legacy_ids and personal_owners is None
    if yaml_refs and not scoped_snapshot:
        personal = set(ids)
    elif yaml_refs:
        personal = {key for key in ids if not key.startswith(("deployment:", "legacy-deployment:"))}
    else:
        personal = set(ids).intersection(personal_owners or {})
    # Unversioned aliases have no source and must be globally unambiguous.
    bound_personal = personal if personal_owners is None else {key for key in personal if personal_owners[key] == owner}
    return McpCatalog.load(
        owner if legacy_ids or bound_personal else None,
        allow_unavailable_deployment=True,
        allow_unavailable_personal=True,
    )


def resolve_batch_mcp_selection(ids: list[str], owner: str | None, personal_owners: dict[str, str] | None, *, legacy_ids: bool) -> list[str]:
    """Freeze each available installation ID together with its catalog."""
    yaml_refs = not legacy_ids and personal_owners is None
    catalog = load_selection_catalog(ids, owner, personal_owners, legacy_ids=legacy_ids)
    scoped = []
    for reference, target in catalog.resolve(ids, owner, personal_owners, legacy_ids=legacy_ids, yaml_refs=yaml_refs).items():
        domain, _ = target
        key = catalog.stable_ids[target]
        revision_alias = legacy_ids and domain == "personal" and reference != key
        if not revision_alias and catalog.scoped_installations.get((domain, key)) == target:
            scoped.append(f"{domain}:{key}")
        elif legacy_ids and catalog.scoped_legacy_installations.get((domain, reference)) == target:
            scoped.append(f"legacy-{domain}:{reference}")
    return list(dict.fromkeys(scoped))
