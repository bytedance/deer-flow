"""Knowledge-base lifecycle and safe read/merge/write of upstream settings."""

from .scope import native_id, require_identity, upstream_object

_BASIC_FIELDS = {"id", "name", "description", "type", "tenant_id"}
_SETTINGS_FIELDS = _BASIC_FIELDS | {"summary_model_id", "embedding_model_id", "indexing_strategy", "wiki_config", "chunking_config"}
_CHUNKING_FIELDS = {
    "chunk_size": "chunkSize",
    "chunk_overlap": "chunkOverlap",
    "separators": "separators",
    "parser_engine_rules": "parserEngineRules",
    "enable_parent_child": "enableParentChild",
    "parent_chunk_size": "parentChunkSize",
    "child_chunk_size": "childChunkSize",
    "strategy": "strategy",
    "token_limit": "tokenLimit",
    "languages": "languages",
    "table_metadata_instructions": "tableMetadataInstructions",
}


def _pick(data, fields):
    return {key: data[key] for key in fields if key in data}


def _settings_payload(library, settings):
    """Rebuild the PUT shape from the two distinct upstream read projections."""
    # Omitted values can turn off parsers, VLM/ASR, graph or question generation.
    # Require fields that describe them; do not invent replacements.
    if not {"summary_model_id", "embedding_model_id", "chunking_config", "vlm_config", "asr_config"} <= library.keys():
        raise ValueError("Library settings are incomplete; save in upstream administration")
    if type(settings.get("hasFiles")) is not bool:
        raise ValueError("Cannot verify whether the library has documents")
    chunk = upstream_object(library["chunking_config"])
    if not {"chunk_size", "chunk_overlap", "separators"} <= chunk.keys():
        raise ValueError("Cannot preserve the current chunking configuration")
    backend = library.get("storage_backend_id") or ""
    if backend:
        native_id(backend)
    provider = ""
    for key in ("storage_provider_config", "storage_config"):
        storage = library.get(key)
        if isinstance(storage, dict) and isinstance(storage.get("provider"), str):
            provider = storage["provider"].strip()
            if provider and provider != "__pending_env__":
                break
            provider = ""
    if not provider and not backend:
        # Do not silently replace a tenant-resolved/unknown storage selection
        # with the upstream update endpoint's local default.
        raise ValueError("Cannot preserve the current storage binding")
    split = {target: chunk[key] for key, target in _CHUNKING_FIELDS.items() if key in chunk}
    vlm, asr = library["vlm_config"], library["asr_config"]
    node, questions = settings.get("nodeExtract"), settings.get("questionGeneration")
    if not isinstance(vlm, dict) or type(vlm.get("enabled")) is not bool or not isinstance(asr, dict) or type(asr.get("enabled")) is not bool:
        raise ValueError("Cannot preserve current multimodal or ASR settings")
    if any((config["enabled"] and not config.get("model_id")) for config in (vlm, asr)):
        raise ValueError("Migrate legacy model bindings in upstream administration before editing")
    if any(vlm.get(key) for key in ("model_name", "base_url", "api_key", "interface_type")):
        raise ValueError("Migrate legacy VLM settings before editing")
    if not isinstance(node, dict) or type(node.get("enabled")) is not bool or not isinstance(questions, dict) or type(questions.get("enabled")) is not bool:
        raise ValueError("Cannot preserve graph and question settings")
    return {
        "llmModelId": native_id(library["summary_model_id"]),
        "embeddingModelId": native_id(library["embedding_model_id"]) if library["embedding_model_id"] else "",
        "documentSplitting": split,
        "vlm_config": vlm,
        "asr_config": asr,
        "multimodal": {"enabled": vlm["enabled"]},
        "storageBackendId": backend,
        "storageProvider": provider,
        "nodeExtract": node,
        "questionGeneration": questions,
    }


class Libraries:
    async def libraries(self, principal):
        _, connections = await self._scope(principal)
        entries = await self.platform._tenant_entries(principal, connections, include_card_metadata=True)
        return {"role": "manager" if principal.is_admin else "viewer", "items": [item for item, _ in entries.values()]}

    async def _library_metadata(self, adapter, connection, native):
        return require_identity(await adapter.execute("library_get", kb=native), connection, id=native)

    async def library_detail(self, principal, resource):
        _, item, connection, adapter = await self._library(principal, resource)
        current = await self._library_metadata(adapter, connection, item["native_base_id"])
        result = _pick(current, _SETTINGS_FIELDS if principal.is_admin else _BASIC_FIELDS)
        if not principal.is_admin:
            strategy = current.get("indexing_strategy")
            # The normal viewer needs only this capability bit to show the Wiki
            # tabs; unsupported/malformed replies do not imply capability.
            if isinstance(strategy, dict) and type(strategy.get("wiki_enabled")) is bool:
                result["indexing_strategy"] = {"wiki_enabled": strategy["wiki_enabled"]}
        return {**item, **result}

    async def create_library(self, principal, body):
        revision, connection, adapter = await self._without_library(principal)
        await self._selected_models(adapter, connection, body.summary_model_id, body.embedding_model_id)
        await self._check_revision(principal, revision, connection)
        created = upstream_object(await adapter.execute("library_create", data=body.model_dump(exclude_none=True)))
        try:
            native = native_id(created.get("id"))
        except ValueError:
            raise RuntimeError("Creation returned no library ID; reconcile before retrying") from None
        current = await self._library_metadata(adapter, connection, native)
        from ..models import resource_key

        return {**_pick(current, _SETTINGS_FIELDS), "resource_id": resource_key(connection.provider, connection.id, native)}

    async def update_library(self, principal, resource, body):
        rev, item, connection, adapter = await self._library(principal, resource, manage=True)
        native = item["native_base_id"]
        old = await self._library_metadata(adapter, connection, native)
        if not isinstance(old.get("name"), str) or not isinstance(old.get("description"), str):
            raise ValueError("Cannot preserve the current library name and description")
        data = {"name": body.name if body.name is not None else old["name"], "description": body.description if body.description is not None else old["description"]}
        if body.config is not None:
            edits = body.config.model_dump(exclude_unset=True)
            if not isinstance(old.get("chunking_config"), dict) or not {"chunk_size", "chunk_overlap", "separators"} <= old["chunking_config"].keys():
                raise ValueError("Cannot preserve the current chunking configuration")
            config = {}
            for name, patch in edits.items():
                prior = old.get(name)
                if name not in old or (prior is not None and not isinstance(prior, dict)):
                    raise ValueError("Cannot preserve the current library configuration")
                config[name] = {**(prior or {}), **patch}
            config.setdefault("chunking_config", old["chunking_config"])
            if config["chunking_config"]["chunk_overlap"] >= config["chunking_config"]["chunk_size"]:
                raise ValueError("Chunk overlap must be smaller than chunk size")
            wiki_model = edits.get("wiki_config", {}).get("synthesis_model_id")
            if wiki_model:
                await self._selected_models(adapter, connection, wiki_model, "")
            data["config"] = config
        await self._check_revision(principal, rev, connection)
        current = await adapter.execute("library_update", kb=native, data=data)
        return {**item, **_pick(require_identity(current, connection, id=native), _SETTINGS_FIELDS)}

    async def delete_library(self, principal, resource, confirm_name):
        rev, item, connection, adapter = await self._library(principal, resource, manage=True)
        native = item["native_base_id"]
        current = await self._library_metadata(adapter, connection, native)
        if confirm_name != current.get("name"):
            raise ValueError("Library name confirmation does not match")
        await self._check_revision(principal, rev, connection)
        await adapter.execute("library_delete", kb=native)
        return {"deleted": True}

    async def library_settings(self, principal, resource, body=None):
        rev, item, connection, adapter = await self._library(principal, resource, manage=True)
        native = item["native_base_id"]
        current = await self._library_metadata(adapter, connection, native)
        settings = upstream_object(await adapter.execute("settings_get", kb=native))
        if type(settings.get("hasFiles")) is not bool:
            raise RuntimeError("Invalid upstream settings projection")
        summary = {
            "llmModelId": current.get("summary_model_id", ""),
            "embeddingModelId": current.get("embedding_model_id", ""),
            "hasFiles": settings["hasFiles"],
        }
        if body is None:
            return summary
        data = _settings_payload(current, settings)
        edits = body.model_dump(exclude_unset=True)
        if settings["hasFiles"] and edits.get("embeddingModelId", data["embeddingModelId"]) != data["embeddingModelId"]:
            raise ValueError("Cannot change an embedding model after documents have been added")
        if all(data.get(key) == value for key, value in edits.items()):
            return summary
        data.update(edits)
        await self._selected_models(adapter, connection, data["llmModelId"], data["embeddingModelId"])
        await self._check_revision(principal, rev, connection)
        await adapter.execute("settings_update", kb=native, data=data)
        observed = await self._library_metadata(adapter, connection, native)
        if observed.get("summary_model_id") != data["llmModelId"] or observed.get("embedding_model_id") != data["embeddingModelId"]:
            raise RuntimeError("Settings readback did not match; reconcile before retrying")
        return {**summary, **edits}
