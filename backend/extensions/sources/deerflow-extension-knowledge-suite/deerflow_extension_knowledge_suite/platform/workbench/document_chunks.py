"""Authorize access to a document's parsed segments."""


class DocumentChunks:
    async def chunks(self, principal, resource, document, *, page, page_size):
        _, item, connection, _ = await self._library(principal, resource)
        return await self._provider_operations(connection).list_chunks(item["native_base_id"], document, page=page, page_size=page_size)

    async def chunk(self, principal, resource, document, chunk):
        _, item, connection, _ = await self._library(principal, resource)
        return await self._provider_operations(connection).chunk(item["native_base_id"], document, chunk)
