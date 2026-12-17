"""Encrypted shared storage for deployment MCP user credentials.

Hosts install a store for their runtime lifetime. Every method is synchronous
and includes SQL or key-file I/O, so async callers use ``asyncio.to_thread``.
Database mode has no fallback to file credentials or deployment authority.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TypeVar

from deerflow.config.credentials_key import CredentialsCipher, CredentialsDecryptError, get_credentials_cipher
from deerflow.persistence.mcp_user_credentials import SqlMcpUserCredentialRepository

T = TypeVar("T")
logger = logging.getLogger(__name__)


class McpCredentialStoreUnavailable(RuntimeError):
    """Storage or the deployment encryption key is unavailable."""


@dataclass(frozen=True)
class McpUserCredential:
    value: str = field(repr=False)
    revision: str


class McpUserCredentialStore:
    def __init__(self, repository: SqlMcpUserCredentialRepository, *, cipher: CredentialsCipher | None = None) -> None:
        self._repo = repository
        self._explicit_cipher = cipher

    def _cipher(self) -> CredentialsCipher:
        return self._explicit_cipher if self._explicit_cipher is not None else get_credentials_cipher()

    def _call(self, operation: Callable[[], T]) -> T:
        try:
            return operation()
        except Exception as exc:
            # SQL and cipher exceptions can render secret-bearing parameters.
            logger.error("MCP credential storage operation failed (%s)", type(exc).__name__)
            raise McpCredentialStoreUnavailable("MCP credential storage is unavailable. Try again later.") from None

    def load(self, owner_user_id: str, server_key: str) -> McpUserCredential | None:
        def read():
            row = self._repo.get(owner_user_id, server_key)
            if row is None or row.credential_enc is None:
                return None
            try:
                value = self._cipher().decrypt_text(row.credential_enc)
            except CredentialsDecryptError:
                return None
            return McpUserCredential(value, row.revision) if value else None

        return self._call(read)

    def revisions(self, owner_user_id: str) -> dict[str, str]:
        return self._call(lambda: self._repo.revisions(owner_user_id))

    def save(self, owner_user_id: str, server_key: str, value: str) -> str:
        if not value or len(value) > 16384 or "\0" in value:
            raise ValueError("Invalid MCP credential")
        return self._call(lambda: self._repo.write(owner_user_id, server_key, self._cipher().encrypt_text(value)))

    def revoke(self, owner_user_id: str, server_key: str) -> str:
        # Keep a versioned tombstone so every worker retires its cached catalog.
        return self._call(lambda: self._repo.write(owner_user_id, server_key, None))


_store: McpUserCredentialStore | None = None


def set_mcp_user_credential_store(store: McpUserCredentialStore | None) -> McpUserCredentialStore | None:
    global _store
    previous, _store = _store, store
    return previous


def get_mcp_user_credential_store() -> McpUserCredentialStore:
    if _store is None:
        raise McpCredentialStoreUnavailable("MCP credential storage requires a configured SQL store.")
    return _store
