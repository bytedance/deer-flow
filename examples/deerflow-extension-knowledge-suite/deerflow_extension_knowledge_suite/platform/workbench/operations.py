"""Compose additional knowledge workbench operations with the shared scope."""

import asyncio

from .document_chunks import DocumentChunks
from .model_diagnostics import ModelDiagnostics
from .retrieval_settings import RetrievalSettings
from .scope import Scope


class ManagementOperations(DocumentChunks, RetrievalSettings, ModelDiagnostics, Scope):
    def __init__(self, platform):
        super().__init__(platform)
        # Same-process serialization complements the client revision. Native
        # WeKnora does not provide a CAS token for this singleton.
        self._retrieval_updates = asyncio.Lock()

    def _provider_operations(self, connection, *, manage=False):
        try:
            from deerflow_extension_knowledge_suite.management.administration.operations import WeKnoraOperations
        except ImportError:
            raise RuntimeError("The WeKnora operations adapter is not installed") from None
        return WeKnoraOperations(
            connection.base_url,
            connection.tenant_id,
            connection.read_api_key_env,
            connection.api_key_env if manage else None,
            transport=self.platform.transport,
        )
