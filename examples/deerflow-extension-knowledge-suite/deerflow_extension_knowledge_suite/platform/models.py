"""Extension-owned policy; executable configuration never comes from HTTP."""

import hashlib
import json
from typing import Literal

from pydantic import AnyHttpUrl, Field, field_validator, model_validator

from deerflow_extension_knowledge_suite.management.contracts import Model, Operation, ProcessingOptions

OPERATIONS = frozenset({"capabilities", "status", "upload", "url", "manual", "reprocess", "cancel"})
AccessOperation = Operation | Literal["browse"]
POLICY_OPERATIONS = OPERATIONS | {"browse"}
TOOLS = frozenset({"knowledge_search", "knowledge_entries_search", "entity_relations_search"})
Role = Literal["blocked", "viewer", "editor", "manager"]
RANK = {"blocked": 0, "viewer": 1, "editor": 2, "manager": 3}
Tool = Literal["knowledge_search", "knowledge_entries_search", "entity_relations_search"]


def resource_key(provider: str, connection: str, base: str) -> str:
    return "kp1_" + hashlib.sha256(json.dumps([provider, connection, base], ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


class Resource(Model):
    base_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,256}$")
    title: str = Field(default="", max_length=300)
    dataset_id: str = Field(min_length=1, max_length=256)
    operations: frozenset[AccessOperation] = POLICY_OPERATIONS
    tools: frozenset[Tool] = TOOLS


class Settings(Model):
    enabled: bool = Field(default=False, strict=True)


class Connection(Model):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    base_url: AnyHttpUrl
    tenant_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    api_key_env: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$", repr=False)
    read_api_key_env: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$", repr=False)
    resources: tuple[Resource, ...] = Field(default=(), max_length=200)
    provider: Literal["weknora"] = "weknora"
    tenant_wide_access: bool = Field(default=False, strict=True)
    management_enabled: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_connection(self):
        url = self.base_url
        if url.username is not None or url.password is not None or url.query is not None or url.fragment is not None or url.path not in {None, "", "/"}:
            raise ValueError("Invalid operator-provisioned endpoint")
        if len({r.base_id for r in self.resources}) != len(self.resources):
            raise ValueError("Duplicate native base identity")
        if self.tenant_wide_access and self.management_enabled and self.read_api_key_env == self.api_key_env:
            raise ValueError("A managed tenant requires separate retrieval and management credential references")
        return self


class EnvironmentConnection(Model):
    """Temporary state marker; neither endpoints nor credential refs are stored."""

    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    tenant_id: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    endpoint_source: Literal["environment"]
    provider: Literal["weknora"] = "weknora"
    tenant_wide_access: bool = Field(default=True, strict=True)
    management_enabled: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def tenant_scope(self):
        if not self.tenant_wide_access:
            raise ValueError("An environment-backed endpoint must be tenant-wide")
        return self


class ResolvedEnvironmentConnection(Connection):
    """Runtime-only endpoint and fixed credential references, never serialized."""

    base_url: AnyHttpUrl = Field(exclude=True, repr=False)
    api_key_env: Literal["WEKNORA_MANAGEMENT_KEY"] | None = Field(default=None, exclude=True, repr=False)
    read_api_key_env: Literal["WEKNORA_RETRIEVE_KEY"] = Field(default="WEKNORA_RETRIEVE_KEY", exclude=True, repr=False)
    tenant_wide_access: Literal[True] = True

    @model_validator(mode="after")
    def management_key_matches_mode(self):
        if self.management_enabled != (self.api_key_env is not None):
            raise ValueError("An environment-backed endpoint requires a management credential only in managed mode")
        return self


class Policy(Model):
    enabled: bool = Field(default=True, strict=True)
    operations: frozenset[AccessOperation] | None = None
    tools: frozenset[Tool] | None = None
    default_tool: Tool | None = None
    processing: ProcessingOptions = Field(default_factory=ProcessingOptions)


class ConnectionPolicy(Policy):
    title: str = Field(default="", max_length=200)


class Space(Policy):
    title: str = Field(min_length=1, max_length=200)
    parent_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    resources: frozenset[str] | None = None
    members: dict[str, Role] = Field(default_factory=dict, max_length=200)

    @field_validator("members")
    @classmethod
    def exact_users(cls, members):
        if any(not user or user != user.strip() or len(user) > 256 for user in members):
            raise ValueError("Use exact bounded host user identities")
        return members


class PlatformPolicy(Model):
    defaults: Policy = Field(default_factory=Policy)
    connections: dict[str, ConnectionPolicy] = Field(default_factory=dict, max_length=20)
    spaces: dict[str, Space] = Field(default_factory=dict, max_length=500)


class Update(Model):
    revision: int = Field(ge=0, strict=True)
    policy: PlatformPolicy


class Grant(Model):
    space: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    resource: str = Field(pattern=r"^kp1_[a-f0-9]{64}$")
    user_id: str = Field(min_length=1, max_length=256)
    operations: frozenset[AccessOperation]

    @model_validator(mode="after")
    def exact_identity(self):
        if self.user_id != self.user_id.strip():
            raise ValueError("Use exact host user identities")
        return self


class DatabaseState(Model):
    authorization_mode: Literal["explicit", "tenant_roles"] = "explicit"
    connections: tuple[Connection | EnvironmentConnection, ...] = Field(default=(), max_length=20)
    policy: PlatformPolicy = Field(default_factory=PlatformPolicy)
    grants: tuple[Grant, ...] = Field(default=(), max_length=20000)

    @model_validator(mode="after")
    def unique(self):
        if len({c.id for c in self.connections}) != len(self.connections):
            raise ValueError("Duplicate connection identity")
        if any(isinstance(c, ResolvedEnvironmentConnection) for c in self.connections):
            raise ValueError("Resolved environment connections cannot be persisted")
        if any(isinstance(c, EnvironmentConnection) for c in self.connections) and (self.authorization_mode != "tenant_roles" or len(self.connections) != 1):
            raise ValueError("An environment-backed endpoint requires tenant-role mode and exactly one connection")
        if len({(g.space, g.resource, g.user_id) for g in self.grants}) != len(self.grants):
            raise ValueError("Duplicate grant identity")
        if self.authorization_mode == "tenant_roles" and (
            self.grants or self.policy.spaces or self.policy.connections or self.policy.defaults.model_fields_set - {"enabled"} or any(isinstance(c, Connection) and c.resources for c in self.connections)
        ):
            raise ValueError("Tenant-role state cannot configure individual grants, spaces, or library policies")
        if self.authorization_mode == "tenant_roles":
            catalogs = [(c.base_url, c.tenant_id) for c in self.connections if isinstance(c, Connection) and c.tenant_wide_access]
            if len(catalogs) != len(set(catalogs)):
                raise ValueError("Duplicate tenant catalog")
        return self


class GrantUpdate(Grant):
    expected_revision: int = Field(ge=0, strict=True)
    add_viewer: bool = Field(default=False, strict=True)


class ResourceBinding(Model):
    space: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    connection_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    base_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,256}$")
    expected_revision: int = Field(ge=0, strict=True)
