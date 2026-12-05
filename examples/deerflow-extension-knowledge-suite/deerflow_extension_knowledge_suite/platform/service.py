"""Space policy is an additional restriction on the existing management provider."""

import asyncio

from deerflow_extension_knowledge_suite.management.catalog import WeKnoraCatalog
from deerflow_extension_knowledge_suite.management.contracts import ManagementContext, ProcessingOptions, ProcessingResult
from deerflow_extension_knowledge_suite.management.weknora import WeKnoraManagement, dataset_identity

from .models import OPERATIONS, ResolvedEnvironmentConnection, resource_key
from .store import RevisionConflict, administrator


class Platform:
    def __init__(self, store, *, transport=None):
        self.store = store
        self.transport = transport
        self.catalog = WeKnoraCatalog(transport=transport)

    async def access(self, principal):
        return await asyncio.to_thread(self.store.access, principal)

    async def grant(self, principal, change):
        return await asyncio.to_thread(
            self.store.replace_grant,
            principal,
            change.space,
            change.resource,
            change.user_id,
            change.operations,
            change.expected_revision,
            add_viewer=change.add_viewer,
        )

    async def candidates(self, principal, connection_id):
        connection = await asyncio.to_thread(self.store.connection, principal, connection_id)
        return await self.catalog.libraries(connection)

    async def bind(self, principal, binding):
        connection = await asyncio.to_thread(self.store.connection, principal, binding.connection_id)
        catalog = await self.catalog.libraries(connection)
        base = next((item for item in catalog["items"] if item["id"] == binding.base_id), None)
        if base is None:
            raise FileNotFoundError("Provider resource unavailable")
        return await asyncio.to_thread(self.store.bind, principal, binding, base["title"])

    async def documents(self, principal, space, resource, page, page_size):
        _, item, connection = await self._admit(principal, space, resource, "browse")
        return await self.catalog.documents(connection, item["native_base_id"], page=page, page_size=page_size)

    async def policy(self, principal):
        return await asyncio.to_thread(self.store.read, principal)

    async def replace(self, principal, policy, revision):
        return await asyncio.to_thread(self.store.replace, principal, policy, revision)

    async def spaces(self, principal):
        return await asyncio.to_thread(self.store.spaces, principal)

    async def _tenant_entries(self, principal, connections, *, include_card_metadata=False):
        # The same read-key catalog is used by chat. No legacy bindings or user
        # grants are consulted; the upstream reader enforces the exact tenant.
        entries = {}
        for conn in connections:
            catalog = await self.catalog.libraries(conn, include_card_metadata=include_card_metadata)
            for row in catalog["items"]:
                base = row["id"]
                key = resource_key(conn.provider, conn.id, base)
                if key in entries:
                    raise RuntimeError("Duplicate library in the tenant catalog")
                operations = {"browse"}
                if principal.is_admin and conn.management_enabled:
                    # The preview relay does not allow URL ingestion.
                    operations.update(OPERATIONS - {"url"} if isinstance(conn, ResolvedEnvironmentConnection) else OPERATIONS)
                entries[key] = (
                    {
                        "resource_id": key,
                        "provider": conn.provider,
                        "connection_id": conn.id,
                        "native_base_id": base,
                        "dataset_id": dataset_identity(conn.base_url, conn.tenant_id, base),
                        "title": row["title"],
                        "operations": sorted(operations),
                        "tools": ["knowledge_search"],
                        "default_tool": None,
                        "processing": {},
                        # Card readers opt into the vetted display fields. Missing
                        # counters stay missing, including on authorization reads.
                        **{field: row[field] for field in ("description", "document_count", "updated_at") if field in row},
                    },
                    conn,
                )
        return entries

    async def effective(self, principal, space_id):
        scope = await asyncio.to_thread(self.store.tenant_scope, principal, space_id)
        if scope is None:
            return await asyncio.to_thread(self.store.effective, principal, space_id)
        revision, connections = scope
        entries = await self._tenant_entries(principal, connections)
        return {"version": 1, "mode": "tenant_roles", "revision": revision, "space_id": space_id, "title": "WeKnora", "role": "manager" if principal.is_admin else "viewer", "resources": [item for item, _ in entries.values()]}

    async def _admit(self, principal, space_id, resource, operation):
        # The administrative floor still applies to every management operation.
        if operation != "browse":
            administrator(principal)
        scope = await asyncio.to_thread(self.store.tenant_scope, principal, space_id)
        if scope is None:
            return await asyncio.to_thread(self.store.admit, principal, space_id, resource, operation)
        revision, connections = scope
        entries = await self._tenant_entries(principal, connections)
        item = entries.get(resource)
        if item is None or operation not in item[0]["operations"]:
            raise PermissionError("Tenant resource operation denied")
        return revision, *item

    def _provider(self, principal, connection, item):
        # The existing adapter repeats the final exact-user check against only the
        # scope obtained from this request's PostgreSQL snapshot, never YAML.
        return WeKnoraManagement(
            {
                "connections": [
                    {
                        "id": connection.id,
                        "base_url": str(connection.base_url),
                        "tenant_id": connection.tenant_id,
                        "api_key_env": connection.api_key_env,
                        "grants": [
                            {
                                "user_id": principal.user_id,
                                "knowledge_base_ids": [item["native_base_id"]],
                                "operations": sorted(set(item["operations"]) & OPERATIONS),
                            }
                        ],
                    }
                ]
            },
            transport=self.transport,
        )

    @staticmethod
    def _result(result, item, document=None):
        try:
            result = ProcessingResult.model_validate(result)
        except ValueError:
            raise RuntimeError("Invalid management result") from None
        if (result.provider, result.connection_id, result.dataset_id) != (item["provider"], item["connection_id"], item["dataset_id"]) or (document is not None and result.document_id != document):
            raise RuntimeError("Management result identity does not match space resource")
        return result

    async def invoke(self, principal, space_id, resource, operation, payload=None, *, document=None, filename=None, content=None):
        revision, item, connection_config = await self._admit(principal, space_id, resource, operation)
        provider = self._provider(principal, connection_config, item)
        context = ManagementContext(principal=principal)
        connection, base = item["connection_id"], item["native_base_id"]
        if operation == "status":
            return self._result(await provider.status(context, connection, base, payload), item, payload)
        capabilities = await provider.capabilities(context, connection, base)
        if operation == "capabilities":
            return capabilities.model_copy(update={"operations": capabilities.operations & set(item["operations"])})
        if operation not in capabilities.operations:
            raise NotImplementedError("Provider does not support this operation")
        if operation in {"manual", "url", "upload"}:
            # Defaults are for NEW documents; an empty reprocess preserves upstream policy.
            supplied = payload.processing if operation != "upload" else payload
            options = ProcessingOptions.model_validate({**item["processing"], **supplied.model_dump(exclude_none=True)})
        else:
            options = payload
        if not options.model_dump(exclude_none=True).keys() <= capabilities.processing_options:
            raise NotImplementedError("Provider does not support selected processing options")
        # Capabilities may involve upstream I/O. Recheck all policy before submitting a write.
        latest, _, _ = await self._admit(principal, space_id, resource, operation)
        if latest != revision:
            raise RevisionConflict("Policy changed during admission; reconcile before retrying")
        if operation in {"manual", "url"}:
            result = await provider.ingest(context, connection, base, payload.model_copy(update={"processing": options}))
            return self._result(result, item)
        if operation == "upload":
            return self._result(await provider.upload(context, connection, base, filename, content, options), item)
        if operation in {"reprocess", "cancel"}:
            return self._result(await provider.process(context, connection, base, document, operation, options), item, document)
        raise ValueError("Unknown management operation")
