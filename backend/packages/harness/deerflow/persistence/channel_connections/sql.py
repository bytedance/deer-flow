"""SQL repository for user-owned IM channel connections."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from deerflow.config.credentials_key import CredentialsCipher
from deerflow.persistence.channel_connections.model import (
    ChannelConnectionRow,
    ChannelConversationRow,
    ChannelCredentialRow,
    ChannelOAuthStateRow,
)
from deerflow.utils.time import coerce_iso

logger = logging.getLogger(__name__)

# Bounded retries for upsert_connection when a concurrent writer commits a
# conflicting row first (same owner identity, or the same active external
# identity guarded by the partial unique index). Each retry re-reads the
# now-visible state, so a small bound converges under realistic contention.
_UPSERT_MAX_ATTEMPTS = 3

# Legacy upserts replace capabilities, which the browser API already omits.
# A legacy rebind invalidates the generation used by earlier receipts.
_BINDING_GENERATION = "_deerflow_binding_generation"
_BINDING_EVENT = "_deerflow_binding_event"


@dataclass(frozen=True, slots=True)
class BindingConfirmation:
    owner_user_id: str
    connection_id: str
    replayed: bool = False


class ChannelCredentialCipher(CredentialsCipher):
    """Historical constructors for the channel-credentials cipher.

    Production passes the deployment cipher from
    ``deerflow.config.credentials_key`` (``DEER_FLOW_CREDENTIALS_KEY``); this
    subclass only keeps the earlier API: a single ``Fernet`` and ``from_key``'s
    SHA-256 passphrase derivation. New values carry ``fernet:v2:``; the
    ``fernet:v1:`` values it wrote before remain readable under the same key.
    """

    def __init__(self, fernet: Fernet) -> None:
        super().__init__([fernet])

    @classmethod
    def from_key(cls, key: str) -> ChannelCredentialCipher:
        digest = hashlib.sha256(key.encode("utf-8")).digest()
        return cls(Fernet(base64.urlsafe_b64encode(digest)))

    def encrypt_text(self, value: str | None) -> str | None:  # type: ignore[override]  # historical None passthrough
        return None if value is None else super().encrypt_text(value)

    def decrypt_text(self, value: str | None) -> str | None:  # type: ignore[override]  # historical None passthrough
        return None if value is None else super().decrypt_text(value)


class ChannelConnectionRepository:
    """Persistence facade for channel connections, credentials, and conversations."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        cipher: CredentialsCipher | None = None,
    ) -> None:
        self.session_factory = session_factory
        self._cipher = cipher

    @staticmethod
    def _new_id() -> str:
        return uuid.uuid4().hex

    @staticmethod
    def binding_id(row: ChannelConnectionRow) -> str:
        """Identify one continuous binding, including connections predating receipts."""
        return (row.capabilities_json or {}).get(_BINDING_GENERATION) or row.id

    @staticmethod
    async def get_current_binding(session: AsyncSession, *, owner_id: str, binding_id: str) -> ChannelConnectionRow | None:
        """Resolve only the original binding, even if a reconnect reused its row."""
        generation = ChannelConnectionRow.capabilities_json[_BINDING_GENERATION].as_string()
        statement = select(ChannelConnectionRow).where(
            ChannelConnectionRow.owner_user_id == owner_id,
            ChannelConnectionRow.status == "connected",
            func.coalesce(generation, ChannelConnectionRow.id) == binding_id,
        )
        return (await session.scalars(statement)).one_or_none()

    @staticmethod
    def _normalize_optional_identity(value: str | None) -> str:
        return value or ""

    @staticmethod
    def _coerce_datetime(value: datetime | None) -> datetime | None:
        if value is None or value.tzinfo is not None:
            return value
        return value.replace(tzinfo=UTC)

    def _encrypt_optional_secret(self, value: str | None) -> str | None:
        if value is None:
            return None
        if self._cipher is None:
            raise RuntimeError("channel connection encryption key is required")
        return self._cipher.encrypt_text(value)

    def _decrypt_optional_secret(self, value: str | None) -> str | None:
        if value is None or self._cipher is None:
            return None
        return self._cipher.decrypt_text(value)

    @staticmethod
    def _connection_to_dict(row: ChannelConnectionRow) -> dict[str, Any]:
        data = row.to_dict()
        data["external_account_id"] = data["external_account_id"] or None
        data["workspace_id"] = data["workspace_id"] or None
        data["scopes"] = data.pop("scopes_json") or []
        data["capabilities"] = dict(data.pop("capabilities_json") or {})
        data["capabilities"].pop(_BINDING_GENERATION, None)
        data["metadata"] = data.pop("metadata_json") or {}
        for key in ("created_at", "updated_at", "last_seen_at", "last_error_at"):
            value = data.get(key)
            if isinstance(value, datetime):
                data[key] = coerce_iso(value)
        return data

    async def upsert_connection(
        self,
        *,
        owner_user_id: str,
        provider: str,
        external_account_id: str | None = None,
        external_account_name: str | None = None,
        workspace_id: str | None = None,
        workspace_name: str | None = None,
        bot_user_id: str | None = None,
        scopes: list[str] | None = None,
        capabilities: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        status: str = "connected",
        binding_attempt_id: str | None = None,
    ) -> dict[str, Any]:
        confirming = binding_attempt_id is not None and status == "connected"

        async def write(session: AsyncSession) -> dict[str, Any]:
            attempt = None
            if confirming:
                attempt = await session.scalar(
                    select(ChannelOAuthStateRow)
                    .where(
                        ChannelOAuthStateRow.state_hash == binding_attempt_id,
                        ChannelOAuthStateRow.owner_user_id == owner_user_id,
                        ChannelOAuthStateRow.provider == provider,
                        ChannelOAuthStateRow.consumed_at.is_not(None),
                    )
                    .with_for_update()
                )
            row = await self._upsert_connection_row(
                session,
                owner_user_id=owner_user_id,
                provider=provider,
                external_account_id=external_account_id,
                external_account_name=external_account_name,
                workspace_id=workspace_id,
                workspace_name=workspace_name,
                bot_user_id=bot_user_id,
                scopes=scopes,
                capabilities=capabilities,
                metadata=metadata,
                status=status,
                attempt=attempt,
            )
            await session.flush()
            return self._connection_to_dict(row)

        return await self._write_connection(write, reserve_sqlite_writer=confirming)

    async def _write_connection[T](
        self,
        write: Callable[[AsyncSession], Awaitable[T]],
        *,
        reserve_sqlite_writer: bool,
    ) -> T:
        async with self.session_factory() as session:
            for attempt in range(_UPSERT_MAX_ATTEMPTS):
                try:
                    if reserve_sqlite_writer and session.get_bind().dialect.name == "sqlite":
                        connection = await session.connection()
                        await connection.exec_driver_sql("BEGIN IMMEDIATE")
                    result = await write(session)
                    await session.commit()
                    return result
                except IntegrityError:
                    # A competing insert can win the unique identity. Roll back
                    # the entire operation, including the binding code, and re-read.
                    await session.rollback()
                    if attempt + 1 == _UPSERT_MAX_ATTEMPTS:
                        raise
        raise AssertionError("Connection write retry limit must be positive")

    async def _upsert_connection_row(
        self,
        session: AsyncSession,
        *,
        owner_user_id: str,
        provider: str,
        external_account_id: str | None,
        external_account_name: str | None = None,
        workspace_id: str | None,
        workspace_name: str | None = None,
        bot_user_id: str | None = None,
        scopes: list[str] | None = None,
        capabilities: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        status: str = "connected",
        attempt: ChannelOAuthStateRow | None = None,
    ) -> ChannelConnectionRow:
        account = self._normalize_optional_identity(external_account_id)
        workspace = self._normalize_optional_identity(workspace_id)
        identity = (
            ChannelConnectionRow.provider == provider,
            ChannelConnectionRow.external_account_id == account,
            ChannelConnectionRow.workspace_id == workspace,
        )
        stmt = select(ChannelConnectionRow).where(ChannelConnectionRow.owner_user_id == owner_user_id, *identity)
        if attempt is not None or provider == "telegram":
            stmt = stmt.with_for_update()
        row = (await session.execute(stmt)).scalar_one_or_none()
        if status == "connected":
            # Revoke the previous owner before flushing the new active row.
            # The partial unique index arbitrates competing first writers.
            transferred = (await session.scalars(select(ChannelConnectionRow.id).where(*identity, ChannelConnectionRow.owner_user_id != owner_user_id, ChannelConnectionRow.status != "revoked"))).all()
            if transferred:
                await session.execute(update(ChannelConnectionRow).where(ChannelConnectionRow.id.in_(transferred)).values(status="revoked"))
                await session.execute(delete(ChannelCredentialRow).where(ChannelCredentialRow.connection_id.in_(transferred)))

        if row is None:
            row = ChannelConnectionRow(id=self._new_id(), owner_user_id=owner_user_id, provider=provider, external_account_id=account, workspace_id=workspace)
        current_generation = None
        if row.status == "connected":
            current_generation = (row.capabilities_json or {}).get(_BINDING_GENERATION)
            if provider == "telegram":
                # Legacy reminders reference the row ID until the first confirmation.
                current_generation = self.binding_id(row)
        reconnecting = row.status == "revoked"
        row.status = status
        row.external_account_name = external_account_name
        row.workspace_name = workspace_name
        row.bot_user_id = bot_user_id
        row.scopes_json = list(scopes or [])
        row.capabilities_json = dict(capabilities or {})
        row.capabilities_json.pop(_BINDING_GENERATION, None)
        row.metadata_json = dict(metadata or {})
        if attempt is None and provider == "telegram" and (reconnecting or current_generation):
            row.capabilities_json[_BINDING_GENERATION] = current_generation or self._new_id()
        if attempt is not None:
            generation = current_generation or self._new_id()
            row.capabilities_json[_BINDING_GENERATION] = generation
            attempt.metadata_json = {
                **(attempt.metadata_json or {}),
                "connection_id": row.id,
                _BINDING_GENERATION: generation,
            }
        session.add(row)
        return row

    async def list_connections(self, owner_user_id: str) -> list[dict[str, Any]]:
        async with self.session_factory() as session:
            result = await session.execute(select(ChannelConnectionRow).where(ChannelConnectionRow.owner_user_id == owner_user_id).order_by(ChannelConnectionRow.updated_at.desc(), ChannelConnectionRow.id.desc()))
            return [self._connection_to_dict(row) for row in result.scalars()]

    async def disconnect_connection(self, *, connection_id: str, owner_user_id: str) -> bool:
        async with self.session_factory() as session:
            row = await session.get(ChannelConnectionRow, connection_id)
            if row is None or row.owner_user_id != owner_user_id:
                return False

            row.status = "revoked"
            credential = await session.get(ChannelCredentialRow, connection_id)
            if credential is not None:
                await session.delete(credential)
            await session.commit()
            return True

    async def disconnect_provider_connections(self, *, provider: str) -> int:
        """Revoke all active user connections for an instance-wide provider removal."""
        async with self.session_factory() as session:
            result = await session.execute(
                select(ChannelConnectionRow.id).where(
                    ChannelConnectionRow.provider == provider,
                    ChannelConnectionRow.status != "revoked",
                )
            )
            connection_ids = [row_id for row_id in result.scalars()]
            if not connection_ids:
                return 0

            await session.execute(update(ChannelConnectionRow).where(ChannelConnectionRow.id.in_(connection_ids)).values(status="revoked"))
            await session.execute(delete(ChannelCredentialRow).where(ChannelCredentialRow.connection_id.in_(connection_ids)))
            await session.commit()
            return len(connection_ids)

    async def store_connection_context(
        self,
        connection_id: str,
        *,
        owner_user_id: str,
        provider: str,
        external_account_id: str,
        workspace_id: str | None,
        extra: dict[str, Any],
    ) -> bool:
        """Merge private context only while the captured binding is still connected."""
        if self._cipher is None:
            raise RuntimeError("channel connection encryption key is required")
        async with self.session_factory() as session:
            # The guarded write locks the parent on both SQLite and PostgreSQL.
            # Transfer/disconnect must finish before this check or wait until
            # our credential write commits, then revoke and delete it normally.
            result = await session.execute(
                update(ChannelConnectionRow)
                .where(
                    ChannelConnectionRow.id == connection_id,
                    ChannelConnectionRow.owner_user_id == owner_user_id,
                    ChannelConnectionRow.provider == provider,
                    ChannelConnectionRow.external_account_id == self._normalize_optional_identity(external_account_id),
                    ChannelConnectionRow.workspace_id == self._normalize_optional_identity(workspace_id),
                    ChannelConnectionRow.status == "connected",
                )
                .values(updated_at=ChannelConnectionRow.updated_at)
            )
            if result.rowcount != 1:
                return False
            row = await session.get(ChannelCredentialRow, connection_id)
            if row is None:
                row = ChannelCredentialRow(connection_id=connection_id)
                session.add(row)
            previous = self._decrypt_optional_secret(row.encrypted_extra_json)
            merged = json.loads(previous) if previous else {}
            merged.update(extra)
            row.encrypted_extra_json = self._encrypt_optional_secret(json.dumps(merged, ensure_ascii=False))
            row.version = (row.version or 0) + 1
            await session.commit()
            return True

    async def store_credentials(
        self,
        connection_id: str,
        *,
        access_token: str | None,
        refresh_token: str | None = None,
        token_type: str | None = None,
        expires_at: datetime | None = None,
        refresh_expires_at: datetime | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if self._cipher is None:
            raise RuntimeError("channel connection encryption key is required")
        async with self.session_factory() as session:
            row = await session.get(ChannelCredentialRow, connection_id)
            if row is None:
                row = ChannelCredentialRow(connection_id=connection_id)
                session.add(row)
            row.encrypted_access_token = self._encrypt_optional_secret(access_token)
            row.encrypted_refresh_token = self._encrypt_optional_secret(refresh_token)
            row.token_type = token_type
            row.expires_at = expires_at
            row.refresh_expires_at = refresh_expires_at
            row.encrypted_extra_json = self._encrypt_optional_secret(json.dumps(extra or {}, ensure_ascii=False))
            row.version = (row.version or 0) + 1
            await session.commit()

    async def get_credentials(self, connection_id: str) -> dict[str, Any] | None:
        if self._cipher is None:
            return None
        async with self.session_factory() as session:
            row = await session.get(ChannelCredentialRow, connection_id)
            if row is None:
                return None
            try:
                extra_raw = self._decrypt_optional_secret(row.encrypted_extra_json)
                return {
                    "connection_id": row.connection_id,
                    "access_token": self._decrypt_optional_secret(row.encrypted_access_token),
                    "refresh_token": self._decrypt_optional_secret(row.encrypted_refresh_token),
                    "token_type": row.token_type,
                    "expires_at": self._coerce_datetime(row.expires_at),
                    "refresh_expires_at": self._coerce_datetime(row.refresh_expires_at),
                    "extra": json.loads(extra_raw) if extra_raw else {},
                }
            except (InvalidToken, UnicodeError, json.JSONDecodeError):
                logger.warning(
                    "Unable to decrypt channel connection credentials; treating credentials as unavailable",
                    exc_info=True,
                )
                return None

    @staticmethod
    def hash_state(state: str) -> str:
        return hashlib.sha256(state.encode("utf-8")).hexdigest()

    async def create_oauth_state(
        self,
        *,
        owner_user_id: str,
        provider: str,
        state: str,
        expires_at: datetime,
        code_verifier: str | None = None,
        nonce_hash: str | None = None,
        redirect_after: str | None = None,
        requested_scopes: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        row = ChannelOAuthStateRow(
            state_hash=self.hash_state(state),
            owner_user_id=owner_user_id,
            provider=provider,
            code_verifier_encrypted=self._encrypt_optional_secret(code_verifier),
            nonce_hash=nonce_hash,
            redirect_after=redirect_after,
            requested_scopes_json=list(requested_scopes or []),
            metadata_json=dict(metadata or {}),
            expires_at=expires_at,
        )
        async with self.session_factory() as session:
            session.add(row)
            await session.commit()

    async def create_oauth_state_within_cap(
        self,
        *,
        owner_user_id: str,
        provider: str,
        state: str,
        expires_at: datetime,
        max_pending: int,
        now: datetime | None = None,
        code_verifier: str | None = None,
        nonce_hash: str | None = None,
        redirect_after: str | None = None,
        requested_scopes: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Atomically enforce the per-(owner, provider) pending cap, then insert.

        delete-expired + count + insert run in a single transaction serialized
        per (owner, provider), so concurrent connect requests cannot each
        observe ``count < max_pending`` and all insert (which would leak past
        the cap). PostgreSQL takes a transaction-scoped advisory lock; SQLite
        serializes writers through the write lock the leading DELETE acquires.

        Returns ``True`` when the row was inserted, ``False`` when the cap is
        already reached.
        """
        current_time = now or datetime.now(UTC)
        async with self.session_factory() as session:
            await self._serialize_oauth_owner_scope(session, owner_user_id, provider)
            # Prune only this owner/provider's expired codes (the ones that affect
            # this cap), not every user's — avoids a global DELETE on each connect
            # POST. Issuing this write first also takes the SQLite database write
            # lock so the count below cannot race a concurrent inserter between
            # count and commit. Stale codes for other owners are pruned globally
            # by consume_oauth_state / delete_expired_oauth_states.
            await session.execute(
                delete(ChannelOAuthStateRow).where(
                    ChannelOAuthStateRow.owner_user_id == owner_user_id,
                    ChannelOAuthStateRow.provider == provider,
                    ChannelOAuthStateRow.expires_at < current_time,
                )
            )
            pending = await session.execute(
                select(func.count())
                .select_from(ChannelOAuthStateRow)
                .where(
                    ChannelOAuthStateRow.owner_user_id == owner_user_id,
                    ChannelOAuthStateRow.provider == provider,
                    ChannelOAuthStateRow.consumed_at.is_(None),
                    ChannelOAuthStateRow.expires_at >= current_time,
                )
            )
            if int(pending.scalar_one()) >= max_pending:
                await session.rollback()
                return False
            session.add(
                ChannelOAuthStateRow(
                    state_hash=self.hash_state(state),
                    owner_user_id=owner_user_id,
                    provider=provider,
                    code_verifier_encrypted=self._encrypt_optional_secret(code_verifier),
                    nonce_hash=nonce_hash,
                    redirect_after=redirect_after,
                    requested_scopes_json=list(requested_scopes or []),
                    metadata_json=dict(metadata or {}),
                    expires_at=expires_at,
                )
            )
            await session.commit()
            return True

    async def _serialize_oauth_owner_scope(self, session: AsyncSession, owner_user_id: str, provider: str) -> None:
        """Serialize concurrent pending-cap transactions for one (owner, provider).

        On PostgreSQL this takes a transaction-scoped advisory lock so concurrent
        issuers run their count+insert one at a time. On SQLite the leading
        DELETE in the caller's transaction already acquires the database write
        lock, which serializes writers, so no extra lock is required.
        """
        try:
            dialect = session.bind.dialect.name if session.bind is not None else ""
        except Exception:
            dialect = ""
        if dialect == "postgresql":
            await session.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": self._oauth_scope_lock_key(owner_user_id, provider)})

    @staticmethod
    def _oauth_scope_lock_key(owner_user_id: str, provider: str) -> int:
        digest = hashlib.sha256(f"{owner_user_id}\x00{provider}".encode()).digest()
        # 63-bit non-negative key for pg_advisory_xact_lock(bigint).
        return int.from_bytes(digest[:8], "big") & 0x7FFFFFFFFFFFFFFF

    async def delete_expired_oauth_states(self, *, now: datetime | None = None) -> int:
        current_time = now or datetime.now(UTC)
        async with self.session_factory() as session:
            result = await session.execute(delete(ChannelOAuthStateRow).where(ChannelOAuthStateRow.expires_at < current_time))
            await session.commit()
            return int(result.rowcount or 0)

    async def count_oauth_states(
        self,
        *,
        owner_user_id: str,
        provider: str,
        active_only: bool = False,
        now: datetime | None = None,
    ) -> int:
        current_time = now or datetime.now(UTC)
        conditions = [
            ChannelOAuthStateRow.owner_user_id == owner_user_id,
            ChannelOAuthStateRow.provider == provider,
        ]
        if active_only:
            conditions.extend(
                [
                    ChannelOAuthStateRow.consumed_at.is_(None),
                    ChannelOAuthStateRow.expires_at >= current_time,
                ]
            )

        async with self.session_factory() as session:
            result = await session.execute(select(func.count()).select_from(ChannelOAuthStateRow).where(*conditions))
            return int(result.scalar_one())

    async def consume_oauth_state(
        self,
        *,
        provider: str,
        state: str,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        current_time = now or datetime.now(UTC)
        state_hash = self.hash_state(state)
        async with self.session_factory() as session:
            await session.execute(delete(ChannelOAuthStateRow).where(ChannelOAuthStateRow.expires_at < current_time))
            row = await session.get(ChannelOAuthStateRow, state_hash)
            if row is None or row.provider != provider or row.consumed_at is not None:
                await session.commit()
                return None
            expires_at = self._coerce_datetime(row.expires_at)
            if expires_at is not None and expires_at < current_time:
                await session.commit()
                return None

            # Conditional UPDATE so two concurrent workers cannot both consume
            # the same binding code: only the writer that flips consumed_at
            # from NULL wins.
            result = await session.execute(
                update(ChannelOAuthStateRow)
                .where(
                    ChannelOAuthStateRow.state_hash == state_hash,
                    ChannelOAuthStateRow.consumed_at.is_(None),
                )
                .values(consumed_at=current_time)
            )
            await session.commit()
            if result.rowcount != 1:
                return None
            return {
                "owner_user_id": row.owner_user_id,
                "attempt_id": state_hash,
                "provider": row.provider,
                "requested_scopes": row.requested_scopes_json or [],
                "metadata": row.metadata_json or {},
                "redirect_after": row.redirect_after,
            }

    async def get_pending_binding_metadata(self, *, provider: str, state: str) -> dict[str, Any] | None:
        """Read metadata for optional preparation before attempting confirmation."""
        statement = select(ChannelOAuthStateRow.metadata_json).where(
            ChannelOAuthStateRow.state_hash == self.hash_state(state),
            ChannelOAuthStateRow.provider == provider,
            ChannelOAuthStateRow.consumed_at.is_(None),
            ChannelOAuthStateRow.expires_at >= datetime.now(UTC),
        )
        async with self.session_factory() as session:
            row = (await session.execute(statement)).one_or_none()
            return dict(row[0] or {}) if row is not None else None

    async def confirm_binding(
        self,
        *,
        provider: str,
        state: str,
        external_account_id: str,
        workspace_id: str | None,
        platform_event_id: str | None = None,
        external_account_name: str | None = None,
        workspace_name: str | None = None,
        workspace_name_from_attempt: Callable[[dict[str, Any]], str | None] | None = None,
        metadata: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> BindingConfirmation | None:
        """Commit a validated platform binding and its browser receipt together.

        The code determines the owner. A replay of the same event can read
        the committed result during the code's lifetime without writing it again.
        The optional name resolver reads the locked attempt's metadata and must
        perform no I/O. Platform lookups belong before confirmation.
        """
        if not state or not external_account_id:
            return None
        state_hash = self.hash_state(state)
        workspace = self._normalize_optional_identity(workspace_id)
        event_fingerprint = self.hash_state(json.dumps((external_account_id, workspace, platform_event_id))) if platform_event_id else None

        async def write(session: AsyncSession) -> BindingConfirmation | None:
            await session.execute(delete(ChannelOAuthStateRow).where(ChannelOAuthStateRow.expires_at < (now or datetime.now(UTC))))
            attempt = await session.scalar(select(ChannelOAuthStateRow).where(ChannelOAuthStateRow.state_hash == state_hash, ChannelOAuthStateRow.provider == provider).with_for_update())
            confirmed_at = now or datetime.now(UTC)
            if attempt is None:
                return None
            expires_at = self._coerce_datetime(attempt.expires_at)
            if expires_at is None or expires_at < confirmed_at:
                return None
            if attempt.consumed_at is not None:
                receipt = attempt.metadata_json or {}
                connection_id = receipt.get("connection_id")
                if event_fingerprint and receipt.get(_BINDING_EVENT) == event_fingerprint and isinstance(connection_id, str):
                    return BindingConfirmation(attempt.owner_user_id, connection_id, replayed=True)
                return None

            attempt_workspace_name = workspace_name_from_attempt(attempt.metadata_json or {}) if workspace_name_from_attempt is not None else None
            row = await self._upsert_connection_row(
                session,
                owner_user_id=attempt.owner_user_id,
                provider=provider,
                external_account_id=external_account_id,
                external_account_name=external_account_name,
                workspace_id=workspace_id,
                workspace_name=attempt_workspace_name or workspace_name,
                metadata=metadata,
                attempt=attempt,
            )
            attempt.consumed_at = confirmed_at
            if event_fingerprint:
                attempt.metadata_json = {**attempt.metadata_json, _BINDING_EVENT: event_fingerprint}
            return BindingConfirmation(attempt.owner_user_id, row.id)

        return await self._write_connection(write, reserve_sqlite_writer=True)

    async def get_binding_connection_id(self, *, owner_user_id: str, provider: str, attempt_id: str, now: datetime | None = None) -> str | None:
        """Read the active connection confirmed by this owner's short-lived binding attempt."""
        async with self.session_factory() as session:
            return await session.scalar(
                select(ChannelConnectionRow.id)
                .join(ChannelOAuthStateRow, ChannelConnectionRow.id == ChannelOAuthStateRow.metadata_json["connection_id"].as_string())
                .where(
                    ChannelOAuthStateRow.state_hash == attempt_id,
                    ChannelOAuthStateRow.owner_user_id == owner_user_id,
                    ChannelOAuthStateRow.provider == provider,
                    ChannelOAuthStateRow.consumed_at.is_not(None),
                    ChannelOAuthStateRow.expires_at >= (now or datetime.now(UTC)),
                    ChannelConnectionRow.owner_user_id == owner_user_id,
                    ChannelConnectionRow.provider == provider,
                    ChannelConnectionRow.status == "connected",
                    ChannelConnectionRow.capabilities_json[_BINDING_GENERATION].as_string() == ChannelOAuthStateRow.metadata_json[_BINDING_GENERATION].as_string(),
                )
            )

    async def find_connection_by_external_identity(
        self,
        *,
        provider: str,
        external_account_id: str,
        workspace_id: str | None = None,
    ) -> dict[str, Any] | None:
        async with self.session_factory() as session:
            result = await session.execute(
                select(ChannelConnectionRow)
                .where(
                    ChannelConnectionRow.provider == provider,
                    ChannelConnectionRow.external_account_id == self._normalize_optional_identity(external_account_id),
                    ChannelConnectionRow.workspace_id == self._normalize_optional_identity(workspace_id),
                    ChannelConnectionRow.status == "connected",
                )
                .order_by(ChannelConnectionRow.updated_at.desc(), ChannelConnectionRow.id.desc())
                .limit(1)
            )
            row = result.scalar_one_or_none()
            return self._connection_to_dict(row) if row is not None else None

    async def set_thread_id(
        self,
        *,
        connection_id: str,
        owner_user_id: str,
        provider: str,
        external_conversation_id: str,
        thread_id: str,
        external_topic_id: str | None = None,
    ) -> None:
        """Bind a conversation to ``thread_id``, creating or updating its row.

        Two writers binding a new conversation (a first message racing ``/new``
        on another task, or two Gateway instances) can both miss the SELECT;
        the later INSERT then violates
        ``uq_channel_conversation_connection_external``. Like
        ``upsert_connection``, that writer rolls back and retries as an update.
        """
        topic_id = external_topic_id or ""
        stmt = select(ChannelConversationRow).where(
            ChannelConversationRow.connection_id == connection_id,
            ChannelConversationRow.external_conversation_id == external_conversation_id,
            ChannelConversationRow.external_topic_id == topic_id,
        )
        async with self.session_factory() as session:
            last_error: IntegrityError | None = None
            for _ in range(_UPSERT_MAX_ATTEMPTS):
                try:
                    row = (await session.execute(stmt)).scalar_one_or_none()
                    if row is None:
                        row = ChannelConversationRow(
                            id=self._new_id(),
                            connection_id=connection_id,
                            owner_user_id=owner_user_id,
                            provider=provider,
                            external_conversation_id=external_conversation_id,
                            external_topic_id=topic_id,
                            thread_id=thread_id,
                        )
                        session.add(row)
                    else:
                        row.thread_id = thread_id
                        row.owner_user_id = owner_user_id
                        row.provider = provider
                    await session.commit()
                    return
                except IntegrityError as exc:
                    last_error = exc
                    await session.rollback()
            raise last_error  # type: ignore[misc]  # loop runs at least once

    async def claim_thread_id(
        self,
        *,
        connection_id: str,
        owner_user_id: str,
        provider: str,
        external_conversation_id: str,
        thread_id: str,
        external_topic_id: str | None = None,
    ) -> str:
        """Bind a conversation to ``thread_id`` unless it is bound already; return its thread.

        The first binding of a conversation, unlike ``set_thread_id``'s
        rebinding (``/new``): two Gateway instances that both created a thread
        for one new conversation must converge on one of them. A single
        ``INSERT ... ON CONFLICT DO NOTHING`` lets the first writer win, and
        the SELECT in the same transaction returns whichever row won (Postgres
        READ COMMITTED reads the peer's committed row; SQLite serializes
        writers).
        """
        topic_id = external_topic_id or ""
        async with self.session_factory() as session:
            insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
            await session.execute(
                insert(ChannelConversationRow)
                .values(
                    id=self._new_id(),
                    connection_id=connection_id,
                    owner_user_id=owner_user_id,
                    provider=provider,
                    external_conversation_id=external_conversation_id,
                    external_topic_id=topic_id,
                    thread_id=thread_id,
                )
                .on_conflict_do_nothing(index_elements=["connection_id", "external_conversation_id", "external_topic_id"])
            )
            bound = (
                await session.execute(
                    select(ChannelConversationRow.thread_id).where(
                        ChannelConversationRow.connection_id == connection_id,
                        ChannelConversationRow.external_conversation_id == external_conversation_id,
                        ChannelConversationRow.external_topic_id == topic_id,
                    )
                )
            ).scalar_one()
            await session.commit()
            return bound

    async def get_thread_id(
        self,
        connection_id: str,
        external_conversation_id: str,
        external_topic_id: str | None = None,
    ) -> str | None:
        async with self.session_factory() as session:
            stmt = select(ChannelConversationRow.thread_id).where(
                ChannelConversationRow.connection_id == connection_id,
                ChannelConversationRow.external_conversation_id == external_conversation_id,
                ChannelConversationRow.external_topic_id == (external_topic_id or ""),
            )
            return (await session.execute(stmt)).scalar_one_or_none()
