"""Versioned management state. It never consults a file or a default DSN."""

from dataclasses import dataclass, field

import psycopg
from psycopg.types.json import Jsonb


class RevisionConflict(Exception):
    """Another operator changed the policy."""


class StorageUnavailable(RuntimeError):
    """The deployment has not initialized the extension schema."""


@dataclass(frozen=True)
class Snapshot:
    revision: int
    document: dict = field(repr=False)


class PostgresState:
    def __init__(self, dsn: str):
        if not isinstance(dsn, str) or not dsn.startswith(("postgresql://", "postgres://")):
            raise ValueError("KNOWLEDGE_PLATFORM_DATABASE_URL must be a PostgreSQL URL")
        self._dsn = dsn

    def _connect(self):
        return psycopg.connect(self._dsn, connect_timeout=3, options="-c statement_timeout=5000 -c lock_timeout=2500")

    def read(self) -> Snapshot:
        with self._connect() as conn:
            row = conn.execute("SELECT revision, document FROM knowledge_platform.state WHERE singleton = true").fetchone()
        if row is None:
            raise StorageUnavailable("Initialize the knowledge_platform schema")
        return Snapshot(revision=row[0], document=row[1])

    def replace(self, document: dict, *, expected_revision: int) -> int:
        if not isinstance(document, dict) or type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("Invalid knowledge policy update")
        with self._connect() as conn:
            row = conn.execute(
                """
                UPDATE knowledge_platform.state SET revision = revision + 1, document = %s
                WHERE singleton = true AND revision = %s RETURNING revision
                """,
                (Jsonb(document), expected_revision),
            ).fetchone()
            if row is None:
                raise RevisionConflict("Policy changed; reload before retrying")
        return row[0]
