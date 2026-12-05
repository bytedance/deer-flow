"""Workspace model registry and explicit checks with an administrator credential."""

from .scope import native_id, upstream_items, upstream_object

_EDITABLE_TYPES = {"KnowledgeQA", "Embedding", "Rerank"}
_MODEL_WRITE = {"name", "display_name", "description", "type", "source", "parameters"}


def _model_identity(row, connection, expected=None):
    row = upstream_object(row)
    found = native_id(row.get("id"))
    if (expected is not None and found != expected) or (row.get("is_builtin") is not True and str(row.get("tenant_id")) != connection.tenant_id):
        raise PermissionError("Model outside the admitted tenant")
    return row


class ModelSettings:
    async def _selected_models(self, adapter, connection, summary, embedding):
        for value, expected_type in ((summary, "KnowledgeQA"), (embedding, "Embedding")):
            if value:
                model = _model_identity(await adapter.execute("models_get", model=value), connection, value)
                if model.get("type") != expected_type or model.get("status") != "active":
                    raise ValueError("Select an active model of the required type")

    async def models(self, principal):
        _, connection, adapter = await self._without_library(principal)
        rows = upstream_items(await adapter.execute("models_list"))
        return {"items": [_model_identity(row, connection) for row in rows if row.get("type") in _EDITABLE_TYPES]}

    async def model(self, principal, model):
        _, connection, adapter = await self._without_library(principal)
        result = _model_identity(await adapter.execute("models_get", model=model), connection, model)
        if result.get("type") not in _EDITABLE_TYPES:
            raise PermissionError("Model type is outside the current interface")
        return result

    async def model_providers(self, principal, model_type):
        _, _, adapter = await self._without_library(principal)
        providers = await adapter.execute("model_providers", params={"model_type": model_type} if model_type else None)
        return {"items": upstream_items(providers)}

    async def model_probe(self, principal, action, body):
        _, _, adapter = await self._without_library(principal)
        data = body.model_dump(exclude_unset=True)
        if action in {"model_test_text", "model_test_rerank"}:
            data.pop("source", None)  # The fixed text/rerank check bodies imply remote.
            if {"dimension", "supportsDimensionOverride"} & data.keys():
                raise ValueError("Embedding-only probe parameters")
        if action.startswith("model_test_"):
            return await adapter.test_registered_draft(action, data)
        return await adapter.execute(action, data=data)

    async def saved_model_probe(self, principal, model, *, api_key=None):
        revision, connection, _ = await self._without_library(principal)
        await self._check_revision(principal, revision, connection)
        from deerflow_extension_knowledge_suite.management.administration.operations import WeKnoraOperations

        operations = WeKnoraOperations(
            connection.base_url,
            connection.tenant_id,
            connection.read_api_key_env,
            connection.api_key_env,
            transport=self.platform.transport,
        )
        return await operations.test_saved_model(model, api_key=api_key)

    async def create_model(self, principal, body):
        revision, connection, adapter = await self._without_library(principal)
        if body.parameters.provider == "weknoracloud":
            raise ValueError("WeKnoraCloud tenant credential provisioning is not enabled")
        await self._check_revision(principal, revision, connection)
        result = await adapter.create_registered_model(body.model_dump(exclude_none=True))
        return _model_identity(result, connection)

    async def change_model(self, principal, model, action, body=None, field=None):
        revision, connection, adapter = await self._without_library(principal)
        current = _model_identity(await adapter.execute("models_get", model=model), connection, model)
        if current.get("is_builtin") is not False or current.get("type") not in _EDITABLE_TYPES:
            raise PermissionError("Built-in or unsupported models cannot be modified")
        data = None if body is None else body.model_dump(exclude_unset=True)
        if action == "models_update":
            if not _MODEL_WRITE <= current.keys() or not isinstance(current["parameters"], dict):
                raise ValueError("Cannot preserve current model settings")
            embedding = data.get("parameters", {}).get("embedding_parameters")
            if embedding is not None:
                if current["type"] != "Embedding":
                    raise ValueError("Embedding parameters belong to embedding models")
                previous = current["parameters"].get("embedding_parameters")
                if not isinstance(previous, dict) or ("dimension" in embedding and embedding["dimension"] != previous.get("dimension")):
                    raise ValueError("Create a new embedding model to change its vector dimension")
                if "supports_dimension_override" in embedding and embedding["supports_dimension_override"] != previous.get("supports_dimension_override", False):
                    raise ValueError("Create a new embedding model to change dimension override")
                # Never forward a saved dimension or override, even as no-ops,
                # so a concurrent native change cannot be reverted by this patch.
                embedding.pop("dimension", None)
                embedding.pop("supports_dimension_override", None)
                if not embedding:
                    del data["parameters"]["embedding_parameters"]
            # Only the submitted, typed patch crosses into the adapter. The
            # adapter re-reads the same model and preserves its native settings
            # when constructing the full WeKnora PUT.
        await self._check_revision(principal, revision, connection)
        result = await adapter.execute(action, model=model, field=field, data=data)
        if action in {"models_delete", "credentials_clear"}:
            return {"deleted": True}
        if action == "models_update":
            return _model_identity(result, connection, model)
        return result
