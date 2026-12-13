"""Synchronous SQLite/PostgreSQL repository. Ciphertext stays opaque here."""

import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from deerflow.persistence.channel_leases.sql import db_now
from deerflow.persistence.mcp_user_credentials.model import McpUserCredentialRow


@dataclass(frozen=True)
class StoredMcpUserCredential:
    credential_enc: str | None = field(repr=False)
    revision: str


class SqlMcpUserCredentialRepository:
    """Every operation blocks and must run off an async caller's event loop."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sf = session_factory

    def get(self, owner_user_id: str, server_key: str) -> StoredMcpUserCredential | None:
        with self._sf() as session:
            row = session.get(McpUserCredentialRow, (owner_user_id, server_key))
            return None if row is None else StoredMcpUserCredential(row.credential_enc, row.revision)

    def revisions(self, owner_user_id: str) -> dict[str, str]:
        row = McpUserCredentialRow
        with self._sf() as session:
            return dict(session.execute(select(row.server_key, row.revision).where(row.owner_user_id == owner_user_id)).all())

    def write(self, owner_user_id: str, server_key: str, credential_enc: str | None) -> str:
        revision = uuid.uuid4().hex
        with self._sf() as session:
            dialect = session.get_bind().dialect.name
            if dialect not in ("sqlite", "postgresql"):
                raise ValueError("Unsupported MCP credential database dialect")
            insert = pg_insert if dialect == "postgresql" else sqlite_insert
            values = {"credential_enc": credential_enc, "revision": revision, "updated_at": db_now(dialect)}
            session.execute(insert(McpUserCredentialRow).values(owner_user_id=owner_user_id, server_key=server_key, **values).on_conflict_do_update(index_elements=["owner_user_id", "server_key"], set_=values))
            session.commit()
        return revision
