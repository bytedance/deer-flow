"""Set and verify the commit durability of one SQLite connection.

``PRAGMA synchronous`` belongs to a connection, not to the database file. Every
writer therefore sets it for itself, and reading it through another connection
proves nothing about the writer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # ``deerflow.config`` imports the extension loader, which imports this package.
    from deerflow.config.database_config import SqliteSynchronous

_SYNCHRONOUS_VALUES: dict[SqliteSynchronous, int] = {"normal": 1, "full": 2}


def _require_durability(requested: SqliteSynchronous, path: str, journal_mode: str, synchronous: int) -> None:
    # SQLite keeps the old journal mode, without an error, when it cannot switch
    # to WAL. An in-memory database always reports "memory" and has no file to sync.
    # A file can report "memory" too, when only its rollback journal is in memory.
    durable = journal_mode == "wal" or (journal_mode == "memory" and not path)
    if durable and synchronous == _SYNCHRONOUS_VALUES[requested]:
        return
    raise RuntimeError(
        f"sqlite_synchronous is {requested!r}, but the connection to {path} reports journal_mode={journal_mode}, synchronous={synchronous}. The setting needs WAL. Move this database to a local disk, or remove sqlite_synchronous."
    )


def apply_sqlite_synchronous(conn: Any, requested: SqliteSynchronous | None) -> None:
    """Apply *requested* to a DBAPI connection, or change nothing when it is ``None``.

    Raises:
        RuntimeError: The connection does not report WAL and the requested level.
    """
    if requested is None:
        return
    cursor = conn.cursor()
    try:
        cursor.execute("PRAGMA database_list")
        path = cursor.fetchone()[2]
        cursor.execute("PRAGMA journal_mode=WAL")
        journal_mode = cursor.fetchone()[0]
        cursor.execute(f"PRAGMA synchronous={requested.upper()}")
        cursor.execute("PRAGMA synchronous")
        synchronous = cursor.fetchone()[0]
    finally:
        cursor.close()
    _require_durability(requested, path, journal_mode, synchronous)


async def apply_sqlite_synchronous_async(conn: Any, requested: SqliteSynchronous | None) -> None:
    """:func:`apply_sqlite_synchronous` for an ``aiosqlite`` connection."""
    if requested is None:
        return
    async with conn.execute("PRAGMA database_list") as cursor:
        path = (await cursor.fetchone())[2]
    async with conn.execute("PRAGMA journal_mode=WAL") as cursor:
        journal_mode = (await cursor.fetchone())[0]
    async with conn.execute(f"PRAGMA synchronous={requested.upper()}"):
        pass
    async with conn.execute("PRAGMA synchronous") as cursor:
        synchronous = (await cursor.fetchone())[0]
    _require_durability(requested, path, journal_mode, synchronous)


def configure_app_connection(conn: Any, synchronous: SqliteSynchronous | None) -> None:
    """Prepare a new connection of an application ORM engine, async or sync.

    The pragmas are per connection, so both engines run this from their SQLAlchemy
    ``connect`` listener. WAL lets readers work beside the single writer. With WAL,
    ``NORMAL`` syncs at checkpoints instead of at every commit. The 30-second
    ``busy_timeout`` covers another Gateway process that is migrating the schema.
    """
    try:
        cursor = conn.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA busy_timeout=30000;")
        finally:
            cursor.close()
        apply_sqlite_synchronous(conn, synchronous)
    except BaseException:
        # The pool drops a connection whose listener raised without closing it.
        conn.close()
        raise
