"""Transactional bounded policy snapshots, independent of host persistence."""

import json
import os
import re
from dataclasses import dataclass
from hmac import compare_digest

from deerflow_extension_knowledge_suite.management.contracts import ProcessingOptions
from deerflow_extension_knowledge_suite.management.weknora import dataset_identity

from .models import (
    POLICY_OPERATIONS,
    RANK,
    TOOLS,
    Connection,
    ConnectionPolicy,
    DatabaseState,
    EnvironmentConnection,
    Grant,
    PlatformPolicy,
    ResolvedEnvironmentConnection,
    Resource,
    Space,
    resource_key,
)
from .postgres import PostgresState, RevisionConflict, StorageUnavailable


def _valid_http_key(key: str) -> bool:
    return bool(key) and all(33 <= ord(char) < 127 for char in key)


def administrator(principal):
    if not principal.user_id or not principal.is_admin or principal.is_internal:
        raise PermissionError("Platform policy requires a human administrator")


def inherited_defaults(policies):
    values, default = {}, None
    for policy in policies:
        values.update(policy.processing.model_dump(exclude_none=True))
        if "default_tool" in policy.model_fields_set:
            default = policy.default_tool
    return values, default


@dataclass(frozen=True)
class _SpaceState:
    space_id: str
    space: Space
    parent: "_SpaceState | None"
    resources: frozenset[str]
    operations: frozenset[str]
    tools: frozenset[str]
    members: dict[str, str]
    enabled: bool
    default_tool: str | None
    default_overridden: bool


class _PolicyTree:
    """One snapshot only: reuse ancestor state, never cache grants across requests."""

    def __init__(self, policy, resources):
        self.policy, self.resources = policy, resources
        self.states, self.processing, self.groups, self.connection_defaults = {}, {}, {}, {}
        self.connections = {}
        for connection, _ in resources.values():
            if connection.id not in self.connections:
                self.connections[connection.id] = policy.connections.get(connection.id, ConnectionPolicy())

    def resolve(self, space_id):
        pending, visited = [], set()
        cursor = space_id
        while cursor is not None and cursor not in self.states:
            if cursor in visited or cursor not in self.policy.spaces:
                raise ValueError("Cyclic or missing space parent")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", cursor):
                raise ValueError("Invalid space identity")
            visited.add(cursor)
            pending.append(cursor)
            cursor = self.policy.spaces[cursor].parent_id
        for key in reversed(pending):
            space = self.policy.spaces[key]
            parent = self.states.get(space.parent_id)
            if parent is None and space.resources is None:
                raise ValueError("Root requires an explicit resource envelope")
            values = {}
            for field, initial in (("resources", frozenset()), ("operations", POLICY_OPERATIONS), ("tools", TOOLS)):
                ceiling = getattr(parent, field) if parent else initial
                value = getattr(space, field)
                if parent is not None and value is not None and not value <= ceiling:
                    raise ValueError(f"Child {field} exceed parent envelope")
                values[field] = ceiling if value is None else value
            members = dict(parent.members) if parent else {}
            if parent and any(RANK[role] > RANK[members.get(user, "blocked")] for user, role in space.members.items()):
                raise ValueError("Child membership exceeds ancestor grant")
            for user, role in space.members.items():
                if role == "blocked":
                    members.pop(user, None)
                else:
                    members[user] = role
            overridden = "default_tool" in space.model_fields_set
            self.states[key] = _SpaceState(
                space_id=key,
                space=space,
                parent=parent,
                **values,
                members=members,
                enabled=space.enabled and (parent.enabled if parent else True),
                default_tool=space.default_tool if overridden else (parent.default_tool if parent else None),
                default_overridden=overridden or (parent.default_overridden if parent else False),
            )
        return self.states[space_id]

    def resource_groups(self, selected):
        if selected not in self.groups:
            groups = {}
            for key in selected:
                if key not in self.resources:
                    raise ValueError("Unknown operator resource")
                connection, base = self.resources[key]
                previous = groups.get(connection.id, (connection, TOOLS))[1]
                groups[connection.id] = (connection, previous & base.tools)
            self.groups[selected] = groups
        return self.groups[selected]

    def default_tool(self, state, connection):
        if state.default_overridden:
            return state.default_tool
        cp = self.connections[connection]
        return cp.default_tool if "default_tool" in cp.model_fields_set else self.policy.defaults.default_tool

    def tools(self, state, connection):
        cp = self.connections[connection]
        return state.tools & (self.policy.defaults.tools if self.policy.defaults.tools is not None else TOOLS) & (cp.tools if cp.tools is not None else TOOLS)

    def defaults(self, state, connection):
        if connection not in self.connection_defaults:
            self.connection_defaults[connection] = inherited_defaults([self.policy.defaults, self.connections[connection]])[0]
        pending, cursor = [], state
        while cursor is not None and cursor.space_id not in self.processing:
            pending.append(cursor)
            cursor = cursor.parent
        values = self.processing[cursor.space_id] if cursor else {}
        for item in reversed(pending):
            values = {**values, **item.space.processing.model_dump(exclude_none=True)}
            self.processing[item.space_id] = values
        return {**self.connection_defaults[connection], **self.processing[state.space_id]}


class Store:
    def __init__(self, dsn: str):
        self.state = PostgresState(dsn)

    @staticmethod
    def _resources(data: DatabaseState):
        return {resource_key(c.provider, c.id, r.base_id): (c, r) for c in data.connections if isinstance(c, Connection) for r in c.resources}

    def _snapshot(self):
        snapshot = self.state.read()
        try:
            data = DatabaseState.model_validate(snapshot.document)
        except ValueError:
            raise StorageUnavailable("Invalid knowledge platform snapshot") from None
        return snapshot.revision, data

    @staticmethod
    def _legacy(data: DatabaseState):
        if data.authorization_mode != "explicit":
            raise PermissionError("Individual spaces and grants are disabled in tenant-role mode")

    @staticmethod
    def _tenant_connections(data: DatabaseState) -> tuple[Connection, ...]:
        if data.authorization_mode != "tenant_roles" or not data.policy.defaults.enabled:
            raise PermissionError("Tenant-wide access has not been enabled")
        return tuple(Store._resolve_environment(c) if isinstance(c, EnvironmentConnection) else c for c in data.connections if c.tenant_wide_access)

    @staticmethod
    def _resolve_environment(marker: EnvironmentConnection) -> ResolvedEnvironmentConnection:
        url = os.environ.get("WEKNORA_BASE_URL", "")
        read_key = os.environ.get("WEKNORA_RETRIEVE_KEY", "")
        if not url.startswith(("http://", "https://")) or "\\" in url or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url) or not _valid_http_key(read_key):
            raise StorageUnavailable("Environment-backed WeKnora connection unavailable")
        management_ref = None
        if marker.management_enabled:
            management_key = os.environ.get("WEKNORA_MANAGEMENT_KEY", "")
            if not _valid_http_key(management_key) or compare_digest(read_key, management_key):
                raise StorageUnavailable("Environment-backed WeKnora connection unavailable")
            management_ref = "WEKNORA_MANAGEMENT_KEY"
        try:
            return ResolvedEnvironmentConnection(
                id=marker.id,
                tenant_id=marker.tenant_id,
                base_url=url,
                api_key_env=management_ref,
                management_enabled=marker.management_enabled,
            )
        except ValueError:
            raise StorageUnavailable("Environment-backed WeKnora connection unavailable") from None

    def tenant_connections(self) -> tuple[Connection, ...]:
        """Trusted backend contract. Callers must verify end-user identity first."""
        _, data = self._snapshot()
        return self._tenant_connections(data)

    def tenant_scope(self, principal, space_id):
        revision, data = self._snapshot()
        if data.authorization_mode == "explicit":
            return None
        if not principal.user_id or principal.is_internal or space_id != "tenant":
            raise PermissionError("Tenant knowledge access denied")
        return revision, self._tenant_connections(data)

    def validate(self, data):
        if not data.policy.connections.keys() <= {c.id for c in data.connections}:
            raise ValueError("Unknown operator connection")
        tree = _PolicyTree(data.policy, self._resources(data))
        for space_id in data.policy.spaces:
            state = tree.resolve(space_id)
            for connection, base_tools in tree.resource_groups(state.resources).values():
                ProcessingOptions.model_validate(tree.defaults(state, connection.id))
                default = tree.default_tool(state, connection.id)
                if default is not None and default not in tree.tools(state, connection.id) & base_tools:
                    raise ValueError("Default tool is outside the effective tool envelope")
        for grant in data.grants:
            if grant.space not in data.policy.spaces:
                raise ValueError("Unknown grant space")
            state = tree.resolve(grant.space)
            if grant.resource not in state.resources:
                raise ValueError("Grant outside space resource envelope")

    def _save(self, data: DatabaseState, revision: int):
        self.validate(data)
        serialized = data.model_dump_json(exclude_unset=True)
        if len(serialized.encode("utf-8")) > 1024 * 1024:
            raise ValueError("Policy exceeds 1 MiB")
        DatabaseState.model_validate_json(serialized)
        return self.state.replace(json.loads(serialized), expected_revision=revision)

    @staticmethod
    def _public_resource(key, connection, resource):
        return {
            "resource_id": key,
            "provider": connection.provider,
            "connection_id": connection.id,
            "native_base_id": resource.base_id,
            "title": resource.title,
            "dataset_id": resource.dataset_id,
        }

    def read(self, principal):
        administrator(principal)
        revision, data = self._snapshot()
        self._legacy(data)
        return {
            "revision": revision,
            "policy": data.policy.model_dump(mode="json", exclude_unset=True),
            "unavailable_resources": [],
            "resources": [self._public_resource(k, c, r) for k, (c, r) in self._resources(data).items()],
        }

    def access(self, principal):
        administrator(principal)
        revision, data = self._snapshot()
        self._legacy(data)
        tree = _PolicyTree(data.policy, self._resources(data))
        return {
            "revision": revision,
            "connections": [{"id": x.id, "provider": x.provider} for x in data.connections],
            "spaces": [{"id": k, "title": v.title, "root": v.parent_id is None, "resources": sorted(tree.resolve(k).resources)} for k, v in data.policy.spaces.items()],
            "resources": [self._public_resource(k, c, r) for k, (c, r) in self._resources(data).items()],
            "grants": [g.model_dump(mode="json") for g in data.grants],
        }

    def replace(self, principal, data, expected_revision):
        administrator(principal)
        revision, original = self._snapshot()
        self._legacy(original)
        if revision != expected_revision:
            raise RevisionConflict
        policy = PlatformPolicy.model_validate(data)
        revision = self._save(original.model_copy(update={"policy": policy}), revision)
        return {"revision": revision, "policy": policy.model_dump(mode="json", exclude_unset=True)}

    def replace_grant(self, principal, space, resource, user_id, operations, expected_revision, *, add_viewer=False):
        administrator(principal)
        revision, data = self._snapshot()
        self._legacy(data)
        if revision != expected_revision:
            raise RevisionConflict
        grant = Grant(space=space, resource=resource, user_id=user_id, operations=operations)
        matched = tuple(g for g in data.grants if (g.space, g.resource, g.user_id) != (space, resource, user_id))
        if grant.operations:
            tree = _PolicyTree(data.policy, self._resources(data))
            resolved = tree.resolve(space)
            role = resolved.members.get(user_id, "blocked")
            if role == "blocked" and add_viewer:
                root = data.policy.spaces[space]
                if root.parent_id is not None or user_id in root.members or grant.operations - {"browse", "capabilities", "status"}:
                    raise ValueError("Only new root-space viewers can be assigned here")
                updated = root.model_copy(update={"members": {**root.members, user_id: "viewer"}})
                policy = data.policy.model_copy(update={"spaces": {**data.policy.spaces, space: updated}})
                data = data.model_copy(update={"policy": policy})
                role = "viewer"
            if role == "blocked" or resource not in resolved.resources:
                raise ValueError("Grant requires membership and a bound resource")
            if role == "viewer" and grant.operations - {"browse", "capabilities", "status"}:
                raise ValueError("Viewer cannot receive management writes")
            matched += (grant,)
        revision = self._save(data.model_copy(update={"grants": matched}), revision)
        return {"revision": revision}

    def connection(self, principal, connection_id):
        administrator(principal)
        _, data = self._snapshot()
        self._legacy(data)
        for config in data.connections:
            if config.id == connection_id:
                return config
        raise FileNotFoundError("Unknown connection")

    def bind(self, principal, binding, title):
        administrator(principal)
        revision, data = self._snapshot()
        self._legacy(data)
        if revision != binding.expected_revision:
            raise RevisionConflict
        space = data.policy.spaces.get(binding.space)
        if space is None or space.parent_id is not None or space.resources is None:
            raise ValueError("Bind resources to an existing root space")
        for registered in data.connections:
            if registered.id == binding.connection_id:
                break
        else:
            raise FileNotFoundError("Unknown connection")
        old = next((r for r in registered.resources if r.base_id == binding.base_id), None)
        resource = old.model_copy(update={"title": title or old.title}) if old else Resource(base_id=binding.base_id, title=title, dataset_id=dataset_identity(registered.base_url, registered.tenant_id, binding.base_id))
        resources = tuple(r for r in registered.resources if r.base_id != binding.base_id) + (resource,)
        connection = registered.model_copy(update={"resources": resources})
        connections = tuple(connection if c.id == connection.id else c for c in data.connections)
        key = resource_key(connection.provider, connection.id, resource.base_id)
        spaces = {**data.policy.spaces, binding.space: space.model_copy(update={"resources": space.resources | {key}})}
        policy = data.policy.model_copy(update={"spaces": spaces})
        revision = self._save(
            data.model_copy(update={"connections": connections, "policy": policy}),
            revision,
        )
        return {"revision": revision, **self._public_resource(key, connection, resource)}

    def _access(self, principal, space_id, tree):
        if not principal.user_id or principal.is_internal or not tree.policy.defaults.enabled or space_id not in tree.policy.spaces:
            raise PermissionError("Space access denied")
        try:
            state = tree.resolve(space_id)
            role = state.members.get(principal.user_id, "blocked")
            if not state.enabled or not RANK[role]:
                raise PermissionError("Space access denied")
            groups = tree.resource_groups(state.resources)
            for connection, tools in groups.values():
                default = tree.default_tool(state, connection.id)
                if tree.connections[connection.id].enabled and default is not None and default not in tree.tools(state, connection.id) & tools:
                    raise PermissionError("Space default tool is unavailable")
        except ValueError:
            raise PermissionError("Space unavailable") from None
        return state, role

    def _effective(self, principal, space_id, revision, data):
        tree = _PolicyTree(data.policy, self._resources(data))
        state, role = self._access(principal, space_id, tree)
        operations = state.operations & (data.policy.defaults.operations if data.policy.defaults.operations is not None else POLICY_OPERATIONS)
        if role == "viewer":
            operations &= {"browse", "capabilities", "status"}
        explicit = {g.resource: g.operations for g in data.grants if g.space == space_id and g.user_id == principal.user_id}
        items = []
        for key in sorted(state.resources):
            conn, base = tree.resources[key]
            cp = tree.connections[conn.id]
            allowed = operations & base.operations & (cp.operations if cp.operations is not None else POLICY_OPERATIONS) & explicit.get(key, frozenset())
            if not cp.enabled or not allowed:
                continue
            items.append(
                {
                    **self._public_resource(key, conn, base),
                    "operations": sorted(allowed),
                    "tools": sorted(tree.tools(state, conn.id) & base.tools),
                    "default_tool": tree.default_tool(state, conn.id),
                    "processing": tree.defaults(state, conn.id),
                }
            )
        return {"version": 1, "revision": revision, "space_id": space_id, "title": state.space.title, "role": role, "resources": items}

    def effective(self, principal, space_id):
        revision, data = self._snapshot()
        self._legacy(data)
        return self._effective(principal, space_id, revision, data)

    def admit(self, principal, space_id, resource, operation):
        revision, data = self._snapshot()
        self._legacy(data)
        for item in self._effective(principal, space_id, revision, data)["resources"]:
            if item["resource_id"] == resource and operation in item["operations"]:
                conn, _ = self._resources(data)[resource]
                return revision, item, conn
        raise PermissionError("Space resource operation denied")

    def spaces(self, principal):
        revision, data = self._snapshot()
        if data.authorization_mode == "tenant_roles":
            if not principal.user_id or principal.is_internal:
                raise PermissionError("Tenant knowledge access denied")
            self._tenant_connections(data)
            return {
                "mode": "tenant_roles",
                "revision": revision,
                "items": [{"space_id": "tenant", "title": "WeKnora", "role": "manager" if principal.is_admin else "viewer"}],
            }
        tree = _PolicyTree(data.policy, self._resources(data))
        items = []
        for space_id in data.policy.spaces:
            try:
                state, role = self._access(principal, space_id, tree)
            except PermissionError:
                continue
            items.append({"space_id": space_id, "title": state.space.title, "role": role})
        return {"revision": revision, "items": items}
