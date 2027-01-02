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
from collections.abc import Hashable, Iterable, Sequence
from datetime import UTC, datetime

from sqlalchemy import Engine, Select, create_engine, delete, event, exists, func, select, text, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from deerflow.config.agents_config import AgentConfig, AgentDefinition, validate_agent_name
from deerflow.config.database_config import SqliteSynchronous
from deerflow.config.paths import get_paths
from deerflow.persistence.agents.base import (
    AgentDeleteOutcome,
    AgentExistsError,
    AgentShare,
    AgentShareConflictError,
    AgentStore,
    parse_agent_config,
)
from deerflow.persistence.agents.model import AgentRow, AgentShareRow
from deerflow.persistence.json_compat import dumps_json_safe
from deerflow.persistence.sqlite_durability import configure_app_connection
from deerflow.persistence.user.model import UserGroupRow, UserRow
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


def _definition(row: AgentRow, *, shared: bool = False) -> AgentDefinition:
    return AgentDefinition(parse_agent_config(row.config or {}, row.name), row.soul or None, shared, row.user_id)


def _shared_with(user_id: str) -> Select[tuple[AgentRow]]:
    """Agents another user shares with one of ``user_id``'s groups, oldest first.

    A share counts only while its owner is an enabled admin: only admins may
    share, and a demoted or disabled account must not keep steering the agents
    of other users.
    """
    member = exists().where(
        AgentShareRow.agent_id == AgentRow.id,
        AgentShareRow.provider == UserGroupRow.provider,
        AgentShareRow.group_name == UserGroupRow.group_name,
        UserGroupRow.user_id == user_id,
    )
    active_admin = exists().where(UserRow.id == AgentRow.user_id, UserRow.system_role == "admin", UserRow.disabled.is_(False))
    # Two groups of one user can each get an agent of the same name from a
    # different owner. The first share target created wins, on every read.
    return select(AgentRow).where(AgentRow.user_id != user_id, member, active_admin).order_by(AgentRow.name, AgentRow.created_at, AgentRow.id)


def visible_agent_owners(name: str, user_id: str) -> Select[tuple[str]]:
    """Owner of the agent ``name`` that ``user_id`` runs, as :meth:`SqlAgentStore.resolve_with_owner` picks it.

    One statement, so a concurrent share change cannot show between the own and
    the shared lookup.
    """
    own = select(AgentRow.user_id).where(AgentRow.user_id == user_id, AgentRow.name == name).scalar_subquery()
    shared = _shared_with(user_id).where(AgentRow.name == name).limit(1).with_only_columns(AgentRow.user_id).scalar_subquery()
    return select(func.coalesce(own, shared))


def _agents_digest(rows: Iterable[tuple[str, str, dict | None, str | None]]) -> str:
    """Deterministic digest over every stored agent row's owner, name, config and soul."""
    payload = [
        {
            "user_id": user_id,
            "name": name,
            "config": config or {},
            "soul": soul or "",
        }
        for user_id, name, config, soul in rows
    ]
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class SqlAgentStore(AgentStore):
    def __init__(self, url: str, *, sqlite_synchronous: SqliteSynchronous | None = None) -> None:
        self._Session = get_sync_sessionmaker(url, sqlite_synchronous=sqlite_synchronous)

    def _row(self, session: Session, name: str, user_id: str) -> AgentRow | None:
        stmt = select(AgentRow).where(AgentRow.user_id == user_id, AgentRow.name == name.lower())
        return session.execute(stmt).scalar_one_or_none()

    def get(self, name: str, *, user_id: str | None = None) -> AgentConfig:
        return self.get_definition(name, user_id=user_id).config

    def get_definition(self, name: str, *, user_id: str | None = None) -> AgentDefinition:
        effective_user = user_id or get_effective_user_id()
        with self._Session() as session:
            row = self._row(session, name, effective_user)
        if row is None:
            raise FileNotFoundError(f"Agent config not found: {name} (user {effective_user})")
        return _definition(row)

    def resolve_with_owner(self, name: str, *, user_id: str | None = None) -> tuple[AgentConfig, str | None]:
        """Resolve an own or shared agent and its owning user in one DB read."""
        effective_user = user_id or get_effective_user_id()
        normalized = name.lower()
        with self._Session() as session:
            row = self._row(session, normalized, effective_user)
            if row is not None:
                return parse_agent_config(row.config or {}, row.name), row.user_id
            shared = session.execute(_shared_with(effective_user).where(AgentRow.name == normalized).limit(1)).scalar_one_or_none()
            if shared is not None:
                return parse_agent_config(shared.config or {}, shared.name), shared.user_id
        raise FileNotFoundError(f"Agent config not found: {name} (user {effective_user})")

    def exists(self, name: str, *, user_id: str | None = None) -> bool:
        effective_user = user_id or get_effective_user_id()
        with self._Session() as session:
            return self._row(session, name, effective_user) is not None

    def get_soul(self, name: str, *, user_id: str | None = None) -> str | None:
        effective_user = user_id or get_effective_user_id()
        with self._Session() as session:
            row = self._row(session, name, effective_user)
        if row is None:
            return None
        return row.soul or None

    def list(self, *, user_id: str | None = None) -> list[AgentConfig]:
        return [agent.config for agent in self.list_definitions(user_id=user_id)]

    def list_definitions(self, *, user_id: str | None = None) -> Sequence[AgentDefinition]:
        effective_user = user_id or get_effective_user_id()
        stmt = select(AgentRow).where(AgentRow.user_id == effective_user).order_by(AgentRow.name.asc())
        with self._Session() as session:
            rows = list(session.execute(stmt).scalars())
        return [_definition(row) for row in rows]

    def list_all(self) -> list[tuple[str, AgentConfig]]:
        stmt = select(AgentRow).order_by(AgentRow.user_id.asc(), AgentRow.name.asc())
        with self._Session() as session:
            rows = list(session.execute(stmt).scalars())
        return [(r.user_id, parse_agent_config(r.config or {}, r.name)) for r in rows]

    def create(self, name: str, config: dict, soul: str, *, user_id: str | None = None) -> None:
        name = validate_agent_name(name, for_creation=True)
        self._insert(name, config, soul, user_id=user_id or get_effective_user_id())

    def import_existing(self, name: str, config: dict, soul: str, *, user_id: str) -> None:
        """Copy an existing file definition during the operator's file-to-db migration.

        Preserve historical Windows device names without relaxing the name
        grammar or exposing the exception through normal create/upsert paths.
        An existing row is still a conflict, so rerunning the import cannot
        overwrite edits to an already imported definition.
        """
        name = validate_agent_name(name)
        self._insert(name, config, soul, user_id=user_id)

    def _insert(self, name: str, config: dict, soul: str, *, user_id: str) -> None:
        now = datetime.now(UTC)
        row = AgentRow(
            id=uuid.uuid4().hex,
            user_id=user_id,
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
            raise AgentExistsError(f"Agent '{name}' already exists for user '{user_id}'") from e

    def update(self, name: str, config: dict | None, soul: str | None, *, user_id: str | None = None, must_exist: bool = False) -> None:
        # Loose check first so a legacy reserved-name row stays editable. The
        # strict rule runs only on the insert path below, after the lookup.
        name = validate_agent_name(name)
        effective_user = user_id or get_effective_user_id()
        with self._Session() as session:
            row = self._row(session, name, effective_user)
            if row is not None:
                self._apply_update(row, config, soul)
                try:
                    session.commit()
                except StaleDataError as e:
                    raise FileNotFoundError(f"Agent was deleted during the update: {name} (user {effective_user})") from e
                return
            if must_exist:
                raise FileNotFoundError(f"Agent config not found: {name} (user {effective_user})")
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
            row_deleted = self.delete_row(session, name, user_id=effective_user)
            session.commit()
        return self.delete_files(name, user_id=effective_user, row_deleted=row_deleted)

    @staticmethod
    def delete_row(session: Session, name: str, *, user_id: str) -> bool:
        """Delete the agent's row in the caller's transaction; the caller commits."""
        result = session.execute(delete(AgentRow).where(AgentRow.user_id == user_id, AgentRow.name == name.lower()))
        return result.rowcount > 0

    @staticmethod
    def delete_files(name: str, *, user_id: str, row_deleted: bool) -> AgentDeleteOutcome:
        """Remove the files next to a deleted row and report the outcome of the delete."""
        agent_dir = get_paths().user_agent_dir(user_id, name)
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

    def _shared_row(self, name: str, user_id: str | None) -> AgentRow | None:
        effective_user = user_id or get_effective_user_id()
        with self._Session() as session:
            if self._row(session, name, effective_user) is not None:
                return None
            return session.execute(_shared_with(effective_user).where(AgentRow.name == name.lower()).limit(1)).scalar_one_or_none()

    def shared_owner(self, name: str, *, user_id: str | None = None) -> str | None:
        row = self._shared_row(name, user_id)
        return row.user_id if row is not None else None

    def get_shared(self, name: str, *, user_id: str | None = None) -> AgentDefinition | None:
        row = self._shared_row(name, user_id)
        return _definition(row, shared=True) if row is not None else None

    def list_shared(self, *, user_id: str | None = None) -> Sequence[AgentDefinition]:
        effective_user = user_id or get_effective_user_id()
        with self._Session() as session:
            seen = set(session.execute(select(AgentRow.name).where(AgentRow.user_id == effective_user)).scalars())
            rows = session.execute(_shared_with(effective_user)).scalars().all()
        shared: list[AgentDefinition] = []
        for row in rows:
            if row.name not in seen:
                seen.add(row.name)
                shared.append(_definition(row, shared=True))
        return shared

    def get_shares(self, name: str, *, user_id: str | None = None) -> list[AgentShare]:
        effective_user = user_id or get_effective_user_id()
        with self._Session() as session:
            row = self._row(session, name, effective_user)
            if row is None:
                raise FileNotFoundError(f"Agent config not found: {name} (user {effective_user})")
            stmt = select(AgentShareRow.provider, AgentShareRow.group_name).where(AgentShareRow.agent_id == row.id)
            return [AgentShare(provider, group) for provider, group in session.execute(stmt.order_by(AgentShareRow.provider, AgentShareRow.group_name))]

    def set_shares(self, name: str, shares: Iterable[AgentShare], *, user_id: str | None = None) -> None:
        effective_user = user_id or get_effective_user_id()
        wanted = sorted(set(shares))
        with self._Session() as session:
            # Order two replacements of the same agent's shares. SQLite ignores
            # FOR UPDATE, so it takes the writer instead.
            if session.get_bind().dialect.name == "sqlite":
                session.execute(text("BEGIN IMMEDIATE"))
            stmt = select(AgentRow).where(AgentRow.user_id == effective_user, AgentRow.name == name.lower()).with_for_update()
            row = session.execute(stmt).scalar_one_or_none()
            if row is None:
                raise FileNotFoundError(f"Agent config not found: {name} (user {effective_user})")
            if wanted:
                self._release_inactive_shares(session, row, wanted)
            session.execute(delete(AgentShareRow).where(AgentShareRow.agent_id == row.id))
            session.add_all(AgentShareRow(agent_id=row.id, provider=share.provider, group_name=share.group, agent_name=row.name) for share in wanted)
            try:
                session.commit()
            except IntegrityError as e:
                # The row lock covers one owner's agent only. Another owner's share
                # that committed after the check above is caught by the unique key.
                raise AgentShareConflictError(f"One of the groups already gets an agent named '{name.lower()}' from another owner") from e

    @staticmethod
    def _release_inactive_shares(session: Session, row: AgentRow, wanted: list[AgentShare]) -> None:
        """Free the names that ``wanted`` needs from owners whose shares no longer count.

        A demoted or disabled owner cannot remove their share anymore, and the
        unique key would reserve the name forever. Raises
        :class:`AgentShareConflictError` if an enabled admin holds one of them.
        """
        same_target = tuple_(AgentShareRow.provider, AgentShareRow.group_name).in_(wanted)
        taken = session.execute(
            select(AgentShareRow.agent_id, AgentShareRow.group_name, AgentRow.user_id).join(AgentRow, AgentRow.id == AgentShareRow.agent_id).where(AgentShareRow.agent_name == row.name, AgentShareRow.agent_id != row.id, same_target)
        ).all()
        if not taken:
            return
        # The lock keeps an owner from regaining admin access between this check and the commit.
        owners = session.execute(select(UserRow).where(UserRow.id.in_({share.user_id for share in taken})).order_by(UserRow.id).with_for_update(read=True)).scalars()
        active = {owner.id for owner in owners if owner.system_role == "admin" and not owner.disabled}
        for share in taken:
            if share.user_id in active:
                raise AgentShareConflictError(f"Group '{share.group_name}' already gets an agent named '{row.name}' from another owner")
        session.execute(delete(AgentShareRow).where(AgentShareRow.agent_id.in_({share.agent_id for share in taken}), same_target))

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
                    AgentRow.config,
                    AgentRow.soul,
                ).order_by(AgentRow.user_id, AgentRow.name)
            ).all()
        return _agents_digest(rows)

    def snapshot(self) -> tuple[Hashable, list[tuple[str, AgentConfig]]]:
        """Return the change token and ``list_all()`` from one table read."""
        with self._Session() as session:
            rows = list(session.execute(select(AgentRow).order_by(AgentRow.user_id.asc(), AgentRow.name.asc())).scalars())
        signature = _agents_digest((row.user_id, row.name, row.config, row.soul) for row in rows)
        agents = [(row.user_id, parse_agent_config(row.config or {}, row.name)) for row in rows]
        return signature, agents
