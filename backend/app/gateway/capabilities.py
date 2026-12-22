"""Adapters over existing integration services; no duplicate credential/config store."""

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import uuid4

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from app.gateway.deps import get_current_user_from_request, is_admin_user
from app.gateway.routers import integrations, mcp, skills
from deerflow.capabilities.business import connection_config
from deerflow.capabilities.catalog import PluginManifest
from deerflow.capabilities.runtime import ambiguous_installation_ids, installation_id
from deerflow.community.cua.installer import CuaInstallError, install_cua_driver
from deerflow.community.cua.status import computer_setup_status
from deerflow.computer.policy import local_driver_refusal
from deerflow.config.app_config import AppConfig
from deerflow.config.computer_use_config import ComputerUseConfig
from deerflow.integrations.lark_cli import get_lark_integration_status
from deerflow.runtime.user_context import get_effective_user_id
from deerflow.utils.file_io import await_drained

logger = logging.getLogger(__name__)


class ComputerUseBlockerStatus(BaseModel):
    code: str
    message: str


class ComputerUseInstallationStatus(BaseModel):
    """Setup projection for the Computer Use panel; codes are stable, messages are operator hints."""

    backend: str | None = None
    ready: bool = False
    blockers: list[ComputerUseBlockerStatus] = Field(default_factory=list)
    pinned_driver_version: str
    # Mirrors the guards of ComputerUseAdapter.install(), not the agent's computer_install gate.
    host_install_available: bool = False
    host_install_refusal: str | None = None
    # The listing never probes native permissions, so these stay null ("not checked").
    permissions: dict[str, bool | None] = Field(default_factory=dict)


class CapabilityInstallation(BaseModel):
    id: str
    plugin_id: str | None = None
    adapter: str
    name: str
    description: str = ""
    selectable: bool = True
    installed: bool = True
    enabled: bool | None = None
    version: str | None = None
    scope: str = "deployment"
    auth_status: str = "unknown"
    health: str = "unknown"
    reference: str
    category: str | None = None
    icon: str | None = None
    computer_use: ComputerUseInstallationStatus | None = None


class InstallationList(BaseModel):
    items: list[CapabilityInstallation] = Field(default_factory=list)
    can_manage: bool = False


@dataclass(frozen=True)
class AdapterContext:
    request: Request
    config: AppConfig
    user_id: str
    scope: Literal["deployment", "user"] = "deployment"


class CapabilityAdapter(Protocol):
    async def list_installations(self, context: AdapterContext) -> list[CapabilityInstallation]: ...

    async def install(self, context: AdapterContext, manifest: PluginManifest, name: str, configuration: dict[str, Any]) -> None: ...


def validate_mcp_connection(configuration: dict[str, Any]) -> None:
    """Validate the normalized transport definition, not manifest form fields."""
    from urllib.parse import urlsplit

    transport = configuration.get("type", configuration.get("transport", "stdio"))
    if not isinstance(transport, str):
        raise HTTPException(422, "Supply a supported MCP transport")
    if transport in {"http", "sse"}:
        url = configuration.get("url")
        valid = False
        try:
            if isinstance(url, str):
                parsed = urlsplit(url)
                _ = parsed.port  # Validate malformed ports too.
                has_http_scheme = parsed.scheme in {"https", "http"}
                has_host = bool(parsed.hostname)
                has_credentials = parsed.username is not None or parsed.password is not None
                has_whitespace = any(c.isspace() for c in url)
                valid = has_http_scheme and has_host and not has_credentials and not parsed.fragment and not has_whitespace
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(422, "Supply an HTTP(S) MCP server URL without embedded credentials")
        return
    if transport != "stdio":
        raise HTTPException(422, "Supply a supported MCP transport and its required connection fields")
    command = configuration.get("command")
    if not isinstance(command, str) or not command.strip():
        raise HTTPException(422, "Supply a supported MCP transport and its required connection fields")


class MCPAdapter:
    async def list_installations(self, context: AdapterContext) -> list[CapabilityInstallation]:
        if context.scope == "user":
            from deerflow.mcp.user_config import read_user_mcp_config

            try:
                raw_config = await asyncio.to_thread(read_user_mcp_config, context.user_id)
            except ValueError as exc:
                mcp._raise_invalid_mcp_configuration(str(exc), cause=exc)
            servers = mcp._mcp_server_responses_from_raw(raw_config)
        else:
            servers = await asyncio.to_thread(mcp._load_raw_mcp_server_responses)
        result = []
        personal_owner_id = context.user_id if context.scope == "user" else None
        ambiguous = ambiguous_installation_ids(
            {name: server.model_dump() for name, server in servers.items()},
            personal_owner_id=personal_owner_id,
        )
        for name, server in servers.items():
            raw = server.model_dump()
            metadata = raw.get("capability") or {}
            metadata = metadata if isinstance(metadata, dict) else {}
            auth = server.user_auth
            if auth and auth.enabled:
                auth_status = "configured" if auth.users.get(context.user_id) else "required"
            elif server.oauth or server.headers or server.env:
                auth_status = "configured"
            else:
                auth_status = "not_required"
            presentation = raw.get("presentation")
            icon = presentation.get("icon") if isinstance(presentation, dict) else None
            # Public discovery projects explicit safe fields, never connection
            # URLs, commands, env, OAuth configuration, or another user's IDs.
            identity = installation_id(name, raw, personal_owner_id=personal_owner_id)
            result.append(
                CapabilityInstallation(
                    id=f"ambiguous:{installation_id(name, {}, personal_owner_id=personal_owner_id)}" if identity in ambiguous else identity,
                    selectable=identity not in ambiguous,
                    health="ambiguous" if identity in ambiguous else "unknown",
                    plugin_id=metadata.get("plugin_id") if isinstance(metadata.get("plugin_id"), str) else None,
                    adapter="mcp",
                    scope=context.scope,
                    name=name,
                    reference=name,
                    description=server.description or "",
                    enabled=server.enabled,
                    version=metadata.get("version") if isinstance(metadata.get("version"), str) else None,
                    auth_status=auth_status,
                    icon=icon if isinstance(icon, str) and icon.startswith("data:image/png;base64,") and len(icon) <= 100_000 else None,
                )
            )
        return result

    async def install(self, context: AdapterContext, manifest: PluginManifest, name: str, configuration: dict[str, Any]) -> None:
        if not name.strip():
            raise HTTPException(422, "Installation name is required")
        if manifest.adapter == "mcp":
            validate_mcp_connection(configuration)
        definition = {**configuration, "capability": {"id": str(uuid4()), "plugin_id": manifest.id, "version": manifest.version}}
        try:
            body = mcp.McpConfigUpdateRequest(mcp_servers={name: mcp.McpServerConfigResponse.model_validate(definition)})
        except ValidationError as error:
            raise HTTPException(422, "Invalid MCP configuration") from error
        if context.scope == "user":
            from app.gateway.routers.personal_mcp import create_servers

            await create_servers(context.request, body)
        else:
            await mcp.create_mcp_servers(context.request, body)


class BusinessAdapter(MCPAdapter):
    """Build only bundled providers; reuse the MCP store, lifecycle and discovery."""

    async def list_installations(self, context: AdapterContext) -> list[CapabilityInstallation]:
        from deerflow.capabilities.business import CREDENTIALS

        return [item for item in await super().list_installations(context) if item.plugin_id in CREDENTIALS]

    async def install(self, context: AdapterContext, manifest: PluginManifest, name: str, configuration: dict[str, Any]) -> None:
        try:
            definition = connection_config(manifest.id, configuration)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        definition["description"] = manifest.description.get("en-US", "")
        await super().install(context, manifest, name, definition)


class LarkAdapter:
    async def list_installations(self, context: AdapterContext) -> list[CapabilityInstallation]:
        status = await asyncio.to_thread(get_lark_integration_status, context.user_id, context.config)
        return [
            CapabilityInstallation(
                id="lark",
                plugin_id="lark",
                adapter="lark",
                name="Lark / Feishu",
                reference="lark",
                installed=status.installed,
                version=status.manifest_version,
                scope="user",
                auth_status="connected" if status.auth.status == "authenticated" and status.auth.verified else "configured" if status.auth.status == "authenticated" else "required",
                health="unknown",
            )
        ]

    async def install(self, context: AdapterContext, manifest: PluginManifest, name: str, configuration: dict[str, Any]) -> None:
        await integrations.install_lark(context.request, context.config)


class SkillAdapter:
    async def list_installations(self, context: AdapterContext) -> list[CapabilityInstallation]:
        # The listing reports the enabled flag, which the storage layer fails
        # closed on an unreadable extensions config; keep this read surface
        # loud about the broken config instead of serving the degraded list.
        # Blocking filesystem IO: always off the event loop, like the scan below.
        await asyncio.to_thread(skills._assert_extensions_config_readable)
        response = await asyncio.to_thread(lambda: skills._get_user_skill_storage(context.config).load_skills(enabled_only=False))
        response = await skills._filter_visible_skills(context.request, context.config, response)
        return [
            CapabilityInstallation(
                id=f"skill:{skill.category}:{skill.name}",
                adapter="skills",
                name=skill.name,
                reference=skill.name,
                description=skill.description,
                category=str(skill.category),
                enabled=skill.enabled,
                scope="user" if str(skill.category) == "custom" else "deployment",
                auth_status="not_required",
            )
            for skill in response
        ]

    async def install(self, context: AdapterContext, manifest: PluginManifest, name: str, configuration: dict[str, Any]) -> None:
        raise HTTPException(422, "Use the existing skill archive upload API")


_COMPUTER_DISABLED_DETAIL = "Computer Use is disabled. Set computer_use.enabled to true in config.yaml."
_COMPUTER_REMOTE_DETAIL = "Computer Use is configured for a remote desktop runtime; nothing is installed on the Gateway host."
_COMPUTER_REFUSED_DETAIL = "Host installation is not allowed in this deployment."


def _host_install_refusal(config: object) -> str | None:
    """Return the refusal code for a Capability Center host install, or None when allowed."""
    cfg = getattr(config, "computer_use", None)
    if not (isinstance(cfg, ComputerUseConfig) and cfg.enabled is True):
        return "DISABLED"
    if cfg.backend != "local_cua_driver":
        return "BACKEND_NOT_LOCAL"
    refusal = local_driver_refusal(config)
    return refusal.code if refusal is not None else None


class ComputerUseAdapter:
    async def list_installations(self, context: AdapterContext) -> list[CapabilityInstallation]:
        status, refusal = await asyncio.to_thread(lambda: (computer_setup_status(context.config, probe_permissions=False), _host_install_refusal(context.config)))
        blocker_codes = {blocker.code for blocker in status.blockers}
        if refusal is None and not status.installed and "LOCAL_UNSUPPORTED_PLATFORM" in blocker_codes:
            refusal = "LOCAL_UNSUPPORTED_PLATFORM"
        return [
            CapabilityInstallation(
                id="computer-use",
                plugin_id="computer-use",
                reference="computer-use",
                adapter="computer_use",
                name="Computer use",
                scope="user",
                installed=status.installed,
                enabled=status.enabled,
                auth_status="configured" if status.ready else "required",
                health="unknown",
                description=status.blockers[0].message if status.blockers else "",
                version=status.driver_version,
                computer_use=ComputerUseInstallationStatus(
                    backend=status.backend,
                    ready=status.ready,
                    blockers=[ComputerUseBlockerStatus(code=blocker.code, message=blocker.message) for blocker in status.blockers],
                    pinned_driver_version=status.pinned_driver_version,
                    host_install_available=refusal is None and not status.installed,
                    host_install_refusal=refusal,
                    permissions=dict(status.permissions),
                ),
            )
        ]

    async def install(self, context: AdapterContext, manifest: PluginManifest, name: str, configuration: dict[str, Any]) -> None:
        refusal = _host_install_refusal(context.config)
        if refusal == "DISABLED":
            raise HTTPException(409, _COMPUTER_DISABLED_DETAIL)
        if refusal == "BACKEND_NOT_LOCAL":
            raise HTTPException(409, _COMPUTER_REMOTE_DETAIL)
        if refusal is not None:
            raise HTTPException(409, _COMPUTER_REFUSED_DETAIL)
        try:
            await await_drained(asyncio.to_thread(install_cua_driver))
        except CuaInstallError as exc:
            if exc.code == "UNSUPPORTED_PLATFORM":
                raise HTTPException(422, "This platform has no pinned cua-driver build.") from None
            logger.exception("Failed to install cua-driver runtime (code=%s)", exc.code)
            raise HTTPException(502, "Failed to install the cua-driver runtime.") from None


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, CapabilityAdapter] = {}

    def register(self, name: str, adapter: CapabilityAdapter) -> None:
        if name in self._adapters:
            raise ValueError(f"Adapter already registered: {name}")
        self._adapters[name] = adapter

    def get(self, name: str) -> CapabilityAdapter:
        adapter = self._adapters.get(name)
        if adapter is None:
            raise HTTPException(422, "This capability only has a setup guide; no installation adapter is available")
        return adapter


registry = AdapterRegistry()
registry.register("mcp", MCPAdapter())
registry.register("business", BusinessAdapter())
registry.register("lark", LarkAdapter())
registry.register("skills", SkillAdapter())
registry.register("computer_use", ComputerUseAdapter())


async def list_installations(adapter: str, request: Request, config: AppConfig, scope: Literal["deployment", "user", "all"] = "deployment") -> InstallationList:
    user_id = get_effective_user_id()
    if scope != "deployment":
        user_id = str((await get_current_user_from_request(request)).id)
    context = AdapterContext(request, config, user_id, "user" if scope == "user" else "deployment")
    items = await registry.get(adapter).list_installations(context)
    if scope == "all" and adapter in {"mcp", "business"}:
        items += await registry.get(adapter).list_installations(AdapterContext(request, config, user_id, "user"))
    return InstallationList(items=items, can_manage=scope == "user" or await is_admin_user(request))
