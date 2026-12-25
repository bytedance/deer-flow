"""SQL-backed agent store (synchronous).

Serves the ``agent_storage.backend: db`` path. It is intentionally synchronous
and uses its own small engine (see :mod:`deerflow.persistence.agents.base` for
why the store is sync). The engine points at the same database the async
persistence layer manages — the ``agents`` table is created by that layer's
Alembic bootstrap (migration ``0006``); this store only reads and writes rows.

Both the sqlite (stdlib) and postgres (psycopg) sync drivers already ship with
the app, so this adds no dependency.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import threading
import uuid
from collections.abc import Hashable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, Text, cast, create_engine, delete, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer, sessionmaker

from deerflow.config.agents_config import AgentConfig, validate_agent_name
from deerflow.config.database_config import SqliteSynchronous
from deerflow.config.paths import get_paths
from deerflow.persistence.agents.base import (
    AgentDeleteOutcome,
    AgentExistsError,
    AgentStore,
    parse_agent_config,
)
from deerflow.persistence.agents.model import AgentRow
from deerflow.persistence.json_compat import dumps_json_safe
from deerflow.persistence.sqlite_durability import configure_app_connection
from deerflow.runtime.user_context import get_effective_user_id

logger = logging.getLogger(__name__)

# Cache sync engines: the store is constructed on demand in multiple places
# (gateway routes, the graph factory) and each process should reuse one
# engine/pool rather than opening a connection per call. The key includes the
# SQLite durability, so a caller never gets an engine with another level. The
# lock keeps two threads first-touching the same key from building — and
# registering connect listeners on — duplicate engines.
_engines: dict[tuple[str, SqliteSynchronous | None], Engine] = {}
_engines_lock = threading.Lock()


def _build_engine(url: str, sqlite_synchronous: SqliteSynchronous | None = None) -> Engine:
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    # Keep JSON columns consistent with the async engine on both backends.
    engine = create_engine(url, future=True, pool_pre_ping=True, connect_args=connect_args, json_serializer=dumps_json_safe)
    if url.startswith("sqlite"):
        # The async engine (persistence/engine.py) uses the same function, so both
        # engines behave identically against the shared database file.
        @event.listens_for(engine, "connect")
        def _configure_sqlite(dbapi_conn, _record):  # noqa: ARG001 — SQLAlchemy contract
            configure_app_connection(dbapi_conn, sqlite_synchronous)

    return engine


def get_sync_sessionmaker(url: str, *, sqlite_synchronous: SqliteSynchronous | None = None) -> sessionmaker[Session]:
    """Return the process-wide synchronous session factory for ``url``.

    Managed subagents use the same SQL engine because both stores are read by
    synchronous graph construction code as well as Gateway worker threads.
    Pass ``database.sqlite_synchronous`` with the URL: SQLite durability is set
    per connection, and the URL does not carry it.
    """
    key = (url, sqlite_synchronous)
    engine = _engines.get(key)
    if engine is None:
        with _engines_lock:
            engine = _engines.get(key)
            if engine is None:
                engine = _build_engine(url, sqlite_synchronous)
                _engines[key] = engine
    return sessionmaker(engine, expire_on_commit=False)


# Compatibility for existing internal callers; new shared stores use the
# public name above.
_get_sessionmaker = get_sync_sessionmaker


def _config_document(config: dict) -> dict:
    """Strip the natural key from the stored document (``name`` is its own column)."""
    return {k: v for k, v in config.items() if k != "name"}


def _decode_config_document(raw: str | None) -> dict[str, Any]:
    """Decode one projected JSON config document inside a per-row error boundary."""
    if raw is None:
        return {}
    decoded = json.loads(raw)
    if decoded is None:
        return {}
    if not isinstance(decoded, dict):
        raise ValueError(f"Agent config must be a JSON object, got {type(decoded).__name__}")
    return decoded


class SqlAgentStore(AgentStore):
    def __init__(self, url: str, *, sqlite_synchronous: SqliteSynchronous | None = None) -> None:
        self._Session = get_sync_sessionmaker(url, sqlite_synchronous=sqlite_synchronous)

    def _row(self, session: Session, name: str, user_id: str) -> AgentRow | None:
        stmt = select(AgentRow).options(defer(AgentRow.config)).where(AgentRow.user_id == user_id, AgentRow.name == name.lower())
        return session.execute(stmt).scalar_one_or_none()

    def get(self, name: str, *, user_id: str | None = None) -> AgentConfig:
        effective_user = user_id or get_effective_user_id()
        stmt = select(AgentRow).where(AgentRow.user_id == effective_user, AgentRow.name == name.lower())
        with self._Session() as session:
            row = session.execute(stmt).scalar_one_or_none()
        if row is None:
            raise FileNotFoundError(f"Agent config not found: {name} (user {effective_user})")
        if row.config is None:
            config_doc: dict[str, Any] = {}
        elif isinstance(row.config, dict):
            config_doc = row.config
        else:
            raise ValueError(f"Agent config must be a JSON object, got {type(row.config).__name__}")
        return parse_agent_config(config_doc, row.name)

    def exists(self, name: str, *, user_id: str | None = None) -> bool:
        effective_user = user_id or get_effective_user_id()
        stmt = select(AgentRow.id).where(AgentRow.user_id == effective_user, AgentRow.name == name.lower())
        with self._Session() as session:
            return session.execute(stmt).scalar_one_or_none() is not None

    def get_soul(self, name: str, *, user_id: str | None = None) -> str | None:
        effective_user = user_id or get_effective_user_id()
        stmt = select(AgentRow.soul).where(AgentRow.user_id == effective_user, AgentRow.name == name.lower())
        with self._Session() as session:
            soul = session.execute(stmt).scalar_one_or_none()
        return soul or None

    def list(self, *, user_id: str | None = None) -> list[AgentConfig]:
        effective_user = user_id or get_effective_user_id()
        # Project stored JSON as text so one corrupt document in SQLite fails
        # inside the per-row guard rather than during ORM row materialization.
        stmt = select(AgentRow.name, cast(AgentRow.config, Text)).where(AgentRow.user_id == effective_user).order_by(AgentRow.name.asc())
        with self._Session() as session:
            rows = session.execute(stmt).all()
        agents: list[AgentConfig] = []
        for name, raw_config in rows:
            try:
                agents.append(parse_agent_config(_decode_config_document(raw_config), name))
            except Exception as e:  # noqa: BLE001 — one unreadable row must not hide the rest
                logger.warning("Skipping agent '%s' for user %s: %s", name, effective_user, e)
        return agents

    def list_all(self) -> list[tuple[str, AgentConfig]]:
        stmt = select(AgentRow.user_id, AgentRow.name, cast(AgentRow.config, Text)).order_by(AgentRow.user_id.asc(), AgentRow.name.asc())
        with self._Session() as session:
            rows = session.execute(stmt).all()
        result: list[tuple[str, AgentConfig]] = []
        for user_id, name, raw_config in rows:
            try:
                result.append((user_id, parse_agent_config(_decode_config_document(raw_config), name)))
            except Exception as e:  # noqa: BLE001 — one unreadable row must not hide the rest
                logger.warning("list_all: skipping agent %s/%s: %s", user_id, name, e)
        return result

    def create(self, name: str, config: dict, soul: str, *, user_id: str | None = None) -> None:
        name = validate_agent_name(name, for_creation=True)
        effective_user = user_id or get_effective_user_id()
        now = datetime.now(UTC)
        row = AgentRow(
            id=uuid.uuid4().hex,
            user_id=effective_user,
            name=name.lower(),
            config=_config_document(config),
            soul=soul or "",
            created_at=now,
            updated_at=now,
        )
        try:
            with self._Session() as session:
                session.add(row)
                session.commit()
        except IntegrityError as e:
            # UNIQUE(user_id, name) turns the check-then-write race into a clean conflict.
            raise AgentExistsError(f"Agent '{name}' already exists for user '{effective_user}'") from e

    def update(self, name: str, config: dict | None, soul: str | None, *, user_id: str | None = None) -> None:
        # Loose check first so a legacy reserved-name row stays editable. The
        # strict rule runs only on the insert path below, after the lookup.
        name = validate_agent_name(name)
        effective_user = user_id or get_effective_user_id()
        with self._Session() as session:
            row = self._row(session, name, effective_user)
            if row is not None:
                self._apply_update(row, config, soul)
                session.commit()
                return
            name = validate_agent_name(name, for_creation=True)
            # Upsert: setup_agent and any first-time write land here. Two
            # concurrent first-time updates (e.g. two setup_agent handshakes) can
            # both see row is None and both insert; UNIQUE(user_id, name) rejects
            # the loser. Re-fetch the winner's row and apply the update to it
            # rather than letting a raw IntegrityError surface as a 500 — a true
            # upsert, symmetric with create()'s conflict handling.
            row = AgentRow(
                id=uuid.uuid4().hex,
                user_id=effective_user,
                name=name.lower(),
                config=_config_document(config or {}),
                soul=soul or "",
            )
            session.add(row)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                existing = self._row(session, name, effective_user)
                if existing is None:
                    raise
                self._apply_update(existing, config, soul)
                session.commit()

    @staticmethod
    def _apply_update(row: AgentRow, config: dict | None, soul: str | None) -> None:
        if config is not None:
            row.config = _config_document(config)
        if soul is not None:
            row.soul = soul

    def delete(self, name: str, *, user_id: str | None = None) -> AgentDeleteOutcome:
        effective_user = user_id or get_effective_user_id()
        with self._Session() as session:
            result = session.execute(delete(AgentRow).where(AgentRow.user_id == effective_user, AgentRow.name == name.lower()))
            session.commit()
            row_deleted = result.rowcount > 0
        agent_dir = get_paths().user_agent_dir(effective_user, name)
        if row_deleted:
            # The agent existed as a row; remove any co-located on-disk memory
            # (deermem file backend) so it is not orphaned. Mirrors the file
            # backend's rmtree, which bundles config + soul + memory.
            if agent_dir.exists():
                shutil.rmtree(agent_dir)
            return "deleted"
        # No agent row. A bare on-disk directory here holds only memory/facts
        # data (in db mode the config lives in the row, not on disk), so preserve
        # it rather than deleting a user's memory (#4279) — do not rmtree it.
        if agent_dir.exists():
            return "not-custom-agent"
        return "missing"

    def signature(self) -> Hashable:
        # The GitHub registry uses this token to decide whether cached agent
        # bindings are still current. Timestamps alone are not sufficient
        # because two writes can reuse the same database timestamp.
        # Computing the digest reads the small agents table only on the
        # registry's cache-freshness check; revisit if agent counts or webhook
        # delivery rates grow enough for this scan to become material.
        with self._Session() as session:
            rows = session.execute(
                select(
                    AgentRow.user_id,
                    AgentRow.name,
                    cast(AgentRow.config, Text),
                    AgentRow.soul,
                ).order_by(AgentRow.user_id, AgentRow.name)
            ).all()

        payload = []
        for user_id, name, raw_config, soul in rows:
            if raw_config is None:
                config_value: Any = {}
            else:
                try:
                    decoded = json.loads(raw_config)
                except ValueError:
                    config_value = {"__unreadable_json__": raw_config}
                else:
                    config_value = {} if decoded is None else decoded
            payload.append(
                {
                    "user_id": user_id,
                    "name": name,
                    "config": config_value,
                    "soul": soul or "",
                }
            )
        serialized = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()
