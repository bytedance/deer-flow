"""Per-request tenant admission shared by the knowledge workbench routes."""

import asyncio
import os
import re
from hmac import compare_digest

from deerflow_extension_knowledge_suite.management.contracts import ManagementCredentialUnavailable

from ..store import RevisionConflict, administrator

_NATIVE_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_RESOURCE = re.compile(r"kp1_[a-f0-9]{64}")


def native_id(value):
    if not isinstance(value, str) or not _NATIVE_ID.fullmatch(value):
        raise ValueError("Invalid upstream resource identity")
    return value


def upstream_object(value):
    if not isinstance(value, dict):
        raise RuntimeError("Invalid upstream object")
    return value


def upstream_items(value):
    if not isinstance(value, list) or len(value) > 1000 or any(not isinstance(item, dict) for item in value):
        raise RuntimeError("Invalid upstream collection")
    return value


def require_identity(data, connection, **identities):
    data = upstream_object(data)
    if str(data.get("tenant_id")) != connection.tenant_id or any(data.get(key) != value for key, value in identities.items()):
        raise PermissionError("Upstream result is outside the admitted tenant resource")
    return data


class Scope:
    def __init__(self, platform):
        self.platform = platform

    async def _scope(self, principal, *, manage=False):
        if manage:
            administrator(principal)
        scope = await asyncio.to_thread(self.platform.store.tenant_scope, principal, "tenant")
        if scope is None:
            raise PermissionError("Tenant-mode administration is not enabled")
        return scope

    async def _library(self, principal, resource, *, manage=False):
        if not isinstance(resource, str) or not _RESOURCE.fullmatch(resource):
            raise ValueError("Invalid library resource identity")
        revision, connections = await self._scope(principal, manage=manage)
        # The trusted read-key catalog supplies membership, not a caller-supplied
        # native ID or a user/KB table. Revocation takes effect on the next call.
        items = await self.platform._tenant_entries(principal, connections)
        if resource not in items:
            raise FileNotFoundError("Library not admitted")
        item, connection = items[resource]
        return revision, item, connection, self._adapter(connection, manage=manage)

    async def _without_library(self, principal):
        revision, connections = await self._scope(principal, manage=True)
        eligible = [connection for connection in connections if connection.management_enabled]
        if len(eligible) != 1:
            raise PermissionError("Exactly one managed tenant connection is required")
        connection = eligible[0]
        return revision, connection, self._adapter(connection, manage=True)

    async def _check_revision(self, principal, revision, connection):
        current, connections = await self._scope(principal, manage=True)
        if current != revision or connection not in connections:
            raise RevisionConflict("Policy changed before mutation")

    def _adapter(self, connection, *, manage=False):
        # Use no management reference in read-only requests, even for administrators.
        if manage:
            if not connection.management_enabled or not connection.api_key_env:
                raise PermissionError("Management is disabled for this tenant connection")
            read = os.getenv(connection.read_api_key_env, "")
            manager = os.getenv(connection.api_key_env, "")
            if not read or not manager or not read.isascii() or not manager.isascii() or compare_digest(read, manager):
                raise ManagementCredentialUnavailable("Separate retrieval and management keys are required")
        try:
            from deerflow_extension_knowledge_suite.management.administration import WeKnoraAdministration
        except ImportError:
            raise RuntimeError("Tenant administration adapter is not installed") from None

        return WeKnoraAdministration(
            connection.base_url,
            connection.tenant_id,
            connection.read_api_key_env,
            connection.api_key_env if manage else None,
            transport=self.platform.transport,
        )
