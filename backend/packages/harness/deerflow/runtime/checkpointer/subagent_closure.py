"""SQLite ownership and closure transactions for a native task's exact checkpoint namespace.

Only the execution can attest that its producers and admitted writes drained.
The store verifies the caller's acknowledged item count and fences future writes
in the same database as LangGraph. It never infers completion from stored rows.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID

import aiosqlite
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from deerflow.config.app_config import AppConfig
from deerflow.runtime.checkpointer.cached_saver import CachedHistorySaver
from deerflow.runtime.checkpointer.seed import _sqlite_writer
from deerflow.utils.file_io import await_drained


class ClosureError(RuntimeError):
    """A writer could not prove ownership or closure."""


class RegistrationRolledBack(ClosureError):
    """Only this failure permits untracked history for a proven fresh address."""


@dataclass(frozen=True, slots=True)
class WriterIdentity:
    """Server identities plus the actual address supplied to the saver, including any counter."""

    thread_id: str
    thread_incarnation: str
    execution_id: str
    checkpoint_ns: str
    parent_run_id: str | None

    def validate(self) -> None:
        required = (self.thread_id, self.thread_incarnation, self.execution_id, self.checkpoint_ns)
        if self.parent_run_id is not None:
            required += (self.parent_run_id,)
        if any(not isinstance(value, str) or not value or "\x00" in value for value in required):
            raise ClosureError("Missing writer identity")
        try:
            execution = UUID(self.execution_id)
        except ValueError as exc:
            raise ClosureError("Invalid execution ID") from exc
        parent, _, tail = self.checkpoint_ns.rpartition("|deerflow_subagent:")
        namespace_id, separator, counter = tail.partition("|")
        if not parent or "|deerflow_subagent:" in parent or str(execution) != self.execution_id or namespace_id != self.execution_id or (separator and not (counter.isascii() and counter.isdecimal())):
            raise ClosureError("Namespace does not identify this native execution")


@dataclass(frozen=True, slots=True)
class ClosureRecord:
    closure_seq: int
    closed_at_ms: int


# Both SQLite saver methods use INSERT, including OR REPLACE and OR IGNORE.
# Count each attempted item BEFORE conflict resolution. A rejected batch must
# also roll back preceding rows and increments on the shared connection.
def _guard_sql(table: str) -> dict[str, str]:
    insert = f"df_dcr_v1_{table}_insert"
    update = f"df_dcr_v1_{table}_update"
    return {
        insert: f"""CREATE TRIGGER {insert} BEFORE INSERT ON {table}
            WHEN NEW.checkpoint_ns <> ''
            BEGIN
                SELECT RAISE(ROLLBACK, 'subagent checkpoint writer closed')
                WHERE EXISTS (
                    SELECT 1 FROM subagent_checkpoint_writers
                    WHERE thread_id = NEW.thread_id AND checkpoint_ns = NEW.checkpoint_ns
                      AND closure_seq IS NOT NULL
                );
                UPDATE subagent_checkpoint_writers SET write_revision = write_revision + 1
                WHERE thread_id = NEW.thread_id AND checkpoint_ns = NEW.checkpoint_ns
                  AND closure_seq IS NULL;
            END""",
        update: f"""CREATE TRIGGER {update} BEFORE UPDATE ON {table}
            WHEN EXISTS (
                SELECT 1 FROM subagent_checkpoint_writers
                WHERE (thread_id = OLD.thread_id AND checkpoint_ns = OLD.checkpoint_ns)
                   OR (thread_id = NEW.thread_id AND checkpoint_ns = NEW.checkpoint_ns)
            )
            BEGIN
                SELECT RAISE(ROLLBACK, 'in-place update of tracked subagent history');
            END""",
    }


_GUARDS = {name: (table, sql) for table in ("checkpoints", "writes") for name, sql in _guard_sql(table).items()}


async def _check_guards(conn: aiosqlite.Connection, *, install: bool = False) -> None:
    rows = await conn.execute_fetchall("SELECT name, tbl_name, sql FROM sqlite_schema WHERE type = 'trigger' AND name GLOB 'df_dcr_v1_*'")
    found = {name: (table, sql) for name, table, sql in rows}
    if found == _GUARDS:
        return
    # Recreating a missing trigger after registration would hide an interval
    # in which a writer could have bypassed the counter or the fence.
    if not install or found or await conn.execute_fetchall("SELECT 1 FROM subagent_checkpoint_writers LIMIT 1"):
        raise ClosureError("Missing or unexpected subagent checkpoint trigger definitions")
    for _, sql in _GUARDS.values():
        async with conn.execute(sql):
            pass
    await _check_guards(conn)


def _same_database(path: str, config: AppConfig) -> bool:
    # Two hard links to the same inode can have distinct WAL files.
    return bool(path) and Path(path).resolve() == Path(config.database.app_sqlite_path).resolve()


class SubagentClosureStore:
    """Loop-local storage primitives. The shared saver remains owned by the runtime."""

    def __init__(self, source: AsyncSqliteSaver) -> None:
        self._source = source
        self._connection_lock = asyncio.Lock()
        self._unusable = False

    @asynccontextmanager
    async def connection_unit(self) -> AsyncIterator[None]:
        """Serialize peer access through rollback, checking health after waiting."""
        async with self._connection_lock:
            if self._unusable:
                raise ClosureError("Subagent checkpoint connection needs restart")
            yield

    @asynccontextmanager
    async def write_unit(self) -> AsyncIterator[None]:
        """The saver releases its lock on error with a partial batch still open.

        A peer on the same connection could read and cache that batch or
        commit it on its next put. Keep the connection until rollback settles.
        """
        async with self.connection_unit():
            try:
                yield
            except BaseException:
                try:
                    async with self._source.lock:
                        if self._source.conn.in_transaction:
                            await self._source.conn.rollback()
                except BaseException:
                    self._unusable = True
                    raise
                raise

    @classmethod
    async def install(cls, saver: BaseCheckpointSaver, config: AppConfig) -> SubagentClosureStore | None:
        """Install guards after both schemas exist, before publishing the peer."""
        source = saver.source_saver if isinstance(saver, CachedHistorySaver) else saver
        if not config.subagent_runtime.checkpoint_enabled or config.database.backend != "sqlite" or not isinstance(source, AsyncSqliteSaver):
            return None
        await source.setup()
        databases = await source.conn.execute_fetchall("PRAGMA database_list")
        path = next((path for _, name, path in databases if name == "main"), "")
        if not await asyncio.to_thread(_same_database, path, config):
            return None
        store = cls(source)
        if await await_drained(store._install_guards()):
            await source.conn.create_function("df_valid_metadata", 1, _valid_metadata, deterministic=True)
            return store
        return None

    async def _install_guards(self) -> bool:
        async with _sqlite_writer(self._source) as conn:
            tables = await conn.execute_fetchall("SELECT name FROM sqlite_schema WHERE type = 'table' AND name IN ('threads_meta', 'subagent_checkpoint_writers')")
            if not tables:
                # Embedded hosts may install only the LangGraph schema.
                await conn.rollback()
                return False
            # SQLite can accept a trigger that refers to missing columns and
            # then fail to prepare *every* insert, including root checkpoints.
            try:
                await conn.execute_fetchall(
                    """SELECT t.thread_id, t.incarnation, w.thread_id, w.checkpoint_ns, w.thread_incarnation,
                              w.execution_id, w.parent_run_id, w.protocol_version, w.write_revision, w.closure_seq, w.closed_at_ms
                       FROM threads_meta AS t, subagent_checkpoint_writers AS w LIMIT 0"""
                )
            except aiosqlite.OperationalError as exc:
                raise ClosureError("Incomplete subagent checkpoint application schema") from exc
            await _check_guards(conn, install=True)
            await conn.commit()
            return True

    async def register(self, writer: WriterIdentity) -> None:
        """Claim a new address before its first write. Never resume an old registration."""
        writer.validate()
        await await_drained(self._register(writer))

    async def _register(self, writer: WriterIdentity) -> None:
        async with self.write_unit(), _sqlite_writer(self._source) as conn:
            await _check_guards(conn)
            params = asdict(writer)
            # The IMMEDIATE transaction keeps this check and the INSERT atomic.
            # An error probing ownership or acknowledging COMMIT is never safe
            # to treat as an optional registration failure.
            fresh = await conn.execute_fetchall(
                """SELECT 1 FROM threads_meta WHERE thread_id = :thread_id AND incarnation = :thread_incarnation
                     AND NOT EXISTS (SELECT 1 FROM checkpoints WHERE thread_id = :thread_id AND checkpoint_ns = :checkpoint_ns)
                     AND NOT EXISTS (SELECT 1 FROM writes WHERE thread_id = :thread_id AND checkpoint_ns = :checkpoint_ns)
                     AND NOT EXISTS (SELECT 1 FROM subagent_checkpoint_writers
                                     WHERE thread_id = :thread_id AND (checkpoint_ns = :checkpoint_ns OR execution_id = :execution_id))""",
                params,
            )
            if not fresh:
                raise ClosureError("Stale thread or previously used execution or namespace")
            try:
                async with conn.execute(
                    """INSERT INTO subagent_checkpoint_writers
                           (thread_id, checkpoint_ns, thread_incarnation, execution_id, parent_run_id, protocol_version, write_revision)
                       VALUES (:thread_id, :checkpoint_ns, :thread_incarnation, :execution_id, :parent_run_id, 1, 0)""",
                    params,
                ) as cursor:
                    if cursor.rowcount != 1:
                        raise ClosureError("Registration did not create a writer")
            except aiosqlite.DatabaseError as exc:
                if not conn.in_transaction:
                    raise
                # _sqlite_writer rolls back before this exception reaches the
                # caller. A rollback failure supersedes this recoverable error.
                raise RegistrationRolledBack("Registration failed for a fresh address") from exc
            await conn.commit()

    async def close_writer(self, writer: WriterIdentity, *, expected_revision: int) -> ClosureRecord:
        """Publish after drain. Repeating the same proven closure preserves its sequence and time."""
        writer.validate()
        if type(expected_revision) is not int or expected_revision <= 0:
            raise ClosureError("Closure requires a positive acknowledged write count")
        return await await_drained(self._close_writer(writer, expected_revision))

    async def _close_writer(self, writer: WriterIdentity, expected_revision: int) -> ClosureRecord:
        params = asdict(writer) | {"expected": expected_revision}
        async with self.write_unit(), _sqlite_writer(self._source) as conn:
            await _check_guards(conn)
            rows = await conn.execute_fetchall(
                """SELECT closure_seq, closed_at_ms
                   FROM subagent_checkpoint_writers AS w
                   JOIN threads_meta AS t ON t.thread_id = w.thread_id AND t.incarnation = w.thread_incarnation
                   WHERE w.thread_id = :thread_id AND checkpoint_ns = :checkpoint_ns
                     AND thread_incarnation = :thread_incarnation AND execution_id = :execution_id
                     AND parent_run_id IS :parent_run_id AND protocol_version = 1 AND write_revision = :expected""",
                params,
            )
            if not rows:
                raise ClosureError("Writer ownership or acknowledged revision mismatch")
            await _check_history(conn, params)
            seq, closed_at = rows[0]
            if seq is None:
                # BEGIN IMMEDIATE orders sibling closures and excludes other
                # writers throughout the evidence checks and conditional update.
                params["now"] = time.time_ns() // 1_000_000
                async with conn.execute(
                    """UPDATE subagent_checkpoint_writers SET
                           closure_seq = (SELECT COALESCE(MAX(closure_seq), 0) + 1 FROM subagent_checkpoint_writers
                                          WHERE thread_id = :thread_id AND thread_incarnation = :thread_incarnation),
                           closed_at_ms = :now
                       WHERE thread_id = :thread_id AND checkpoint_ns = :checkpoint_ns AND write_revision = :expected
                         AND closure_seq IS NULL
                       RETURNING closure_seq, closed_at_ms""",
                    params,
                ) as cursor:
                    updated = await cursor.fetchone()
                    if not updated:
                        raise ClosureError("Writer changed during closure")
                    seq, closed_at = updated
            if any(type(value) is not int or value <= 0 for value in (seq, closed_at)):
                raise ClosureError("Invalid checkpoint closure sequence or time")
            await conn.commit()
            return ClosureRecord(seq, closed_at)


def _valid_metadata(raw: bytes | None) -> bool:
    # SQLite's json_valid can stop at a raw NUL and accept invalid UTF-8.
    # Parse the complete bytes, leaving duplicate identity keys to json_each.
    if raw is None:
        return False
    try:
        return isinstance(json.loads(raw.decode("utf-8")), dict)
    except (ValueError, RecursionError):
        return False


async def _check_history(conn: aiosqlite.Connection, params: dict) -> None:
    """Reject missing, malformed and conflicting identities without reading checkpoint payloads."""
    # json_extract picks the first duplicate key, whereas LangGraph's JSON
    # decoder keeps the last. Count the decoded top-level keys before trusting
    # either identity. Keep the standalone inventory's checks in sync.
    rows = await conn.execute_fetchall(
        """WITH history AS (
               SELECT CAST(metadata AS TEXT) AS meta, CAST(metadata AS BLOB) AS raw FROM checkpoints
                WHERE thread_id = :thread_id AND checkpoint_ns = :checkpoint_ns
           )
           SELECT count(*), count(CASE WHEN json_valid(meta) AND df_valid_metadata(raw) THEN
               CASE WHEN (SELECT count(*) = 1 AND max(type = 'text' AND atom = :execution_id)
                          FROM json_each(meta) WHERE key = 'deerflow_subagent_execution_id')
                      AND (SELECT CASE count(*)
                                      WHEN 0 THEN :parent_run_id IS NULL
                                      WHEN 1 THEN max(type IN ('text', 'null') AND atom IS :parent_run_id)
                                  END
                           FROM json_each(meta) WHERE key = 'deerflow_parent_run_id')
                    THEN 1 END END)
           FROM history""",
        params,
    )
    total, matching = rows[0]
    if not total or total != matching:
        raise ClosureError("Missing or conflicting child checkpoint metadata")
    orphan = await conn.execute_fetchall(
        """SELECT 1 FROM writes AS w WHERE w.thread_id = :thread_id AND w.checkpoint_ns = :checkpoint_ns
           AND NOT EXISTS (SELECT 1 FROM checkpoints AS c
                           WHERE c.thread_id = w.thread_id AND c.checkpoint_ns = w.checkpoint_ns AND c.checkpoint_id = w.checkpoint_id)
           LIMIT 1""",
        params,
    )
    if orphan:
        raise ClosureError("Child writes without a matching checkpoint")
