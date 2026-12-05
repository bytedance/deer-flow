"""Read, merge and compare revisions of tenant retrieval defaults."""

import hashlib
import json
from hmac import compare_digest

from ..store import RevisionConflict
from .scope import require_identity


def _revision(policy_revision, connection, config):
    target = [policy_revision, connection.id, connection.tenant_id, str(connection.base_url), config]
    normalized = json.dumps(target, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(normalized).hexdigest()


class RetrievalSettings:
    async def retrieval_settings(self, principal):
        policy_revision, connection, _ = await self._without_library(principal)
        config = await self._provider_operations(connection, manage=True).retrieval_settings()
        return {"revision": _revision(policy_revision, connection, config), "config": config}

    async def update_retrieval_settings(self, principal, revision, patch):
        async with self._retrieval_updates:
            policy_revision, connection, _ = await self._without_library(principal)
            adapter = self._provider_operations(connection, manage=True)
            before = await adapter.retrieval_settings()
            if not compare_digest(revision, _revision(policy_revision, connection, before)):
                raise RevisionConflict("Retrieval settings changed; reload before saving")
            touched_model = patch.get("rerank_model_id")
            if touched_model:
                model = require_identity(await adapter.execute("models_get", model=touched_model), connection, id=touched_model)
                if model.get("status") != "active" or model.get("type") != "Rerank":
                    raise ValueError("Select an active rerank model in this tenant")
            await self._check_revision(principal, policy_revision, connection)
            merged = {**before, **patch}
            updated = await adapter.replace_retrieval_settings(merged)
            return {"revision": _revision(policy_revision, connection, updated), "config": updated}
