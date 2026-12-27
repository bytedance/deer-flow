"""Tests for per-user IM channel connection persistence."""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from _repository_race_helpers import miss_select_factory
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import DropSchema
from support.postgres import asyncpg_test_url

from deerflow.persistence.channel_connections import (
    ChannelConnectionRepository,
    ChannelConnectionRow,
    ChannelConversationRow,
    ChannelCredentialCipher,
    ChannelCredentialRow,
    ChannelOAuthStateRow,
)
from deerflow.persistence.channel_connections.sql import _UPSERT_MAX_ATTEMPTS


@pytest.fixture
async def repo(tmp_path, request):
    from deerflow.persistence.engine import close_engine, get_engine, get_session_factory, init_engine

    schema = None
    if getattr(request, "param", "sqlite") == "postgres":
        uri = os.environ.get("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI")
        schema = f"channel_connections_{uuid4().hex}"
        await init_engine("postgres", url=asyncpg_test_url(uri), postgres_schema=schema)
    else:
        await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'channels.db'}", sqlite_dir=str(tmp_path))
    try:
        yield ChannelConnectionRepository(
            get_session_factory(),
            cipher=ChannelCredentialCipher.from_key("test-encryption-key"),
        )
    finally:
        if schema:
            async with get_engine().begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True))
        await close_engine()


class TestChannelConnectionRepository:
    @pytest.mark.anyio
    async def test_connections_are_listed_per_owner(self, repo):
        alice = await repo.upsert_connection(
            owner_user_id="alice",
            provider="slack",
            external_account_id="U-alice",
            external_account_name="Alice",
            workspace_id="T1",
            workspace_name="Team One",
            scopes=["chat:write"],
        )
        await repo.upsert_connection(
            owner_user_id="bob",
            provider="slack",
            external_account_id="U-bob",
            external_account_name="Bob",
            workspace_id="T1",
            workspace_name="Team One",
            scopes=["chat:write"],
        )

        results = await repo.list_connections("alice")

        assert [item["id"] for item in results] == [alice["id"]]
        assert results[0]["owner_user_id"] == "alice"
        assert results[0]["provider"] == "slack"
        assert results[0]["scopes"] == ["chat:write"]
        assert "encrypted_access_token" not in results[0]

    @pytest.mark.anyio
    async def test_upsert_connection_updates_existing_provider_identity(self, repo):
        first = await repo.upsert_connection(
            owner_user_id="alice",
            provider="telegram",
            external_account_id="42",
            external_account_name="Alice",
            workspace_id=None,
            workspace_name=None,
            status="pending",
        )
        second = await repo.upsert_connection(
            owner_user_id="alice",
            provider="telegram",
            external_account_id="42",
            external_account_name="Alice Telegram",
            workspace_id=None,
            workspace_name=None,
            status="connected",
        )

        assert second["id"] == first["id"]
        assert second["status"] == "connected"
        assert second["external_account_name"] == "Alice Telegram"
        assert len(await repo.list_connections("alice")) == 1

    @pytest.mark.anyio
    async def test_upsert_connection_transfers_external_identity_between_owners(self, repo):
        await repo.upsert_connection(
            owner_user_id="alice",
            provider="slack",
            external_account_id="U-shared",
            workspace_id="T1",
            status="connected",
        )

        bob = await repo.upsert_connection(
            owner_user_id="bob",
            provider="slack",
            external_account_id="U-shared",
            workspace_id="T1",
            status="connected",
        )

        alice_rows = await repo.list_connections("alice")
        resolved = await repo.find_connection_by_external_identity(
            provider="slack",
            external_account_id="U-shared",
            workspace_id="T1",
        )

        assert alice_rows[0]["status"] == "revoked"
        assert bob["status"] == "connected"
        assert resolved is not None
        assert resolved["owner_user_id"] == "bob"
        assert resolved["id"] == bob["id"]

    @pytest.mark.anyio
    async def test_active_identity_unique_index_rejects_second_connected_owner(self, repo):
        # The single-active-owner invariant must be enforced by the database, not
        # only by the app-level revoke step (which can race under READ COMMITTED).
        from sqlalchemy.exc import IntegrityError

        await repo.upsert_connection(
            owner_user_id="alice",
            provider="slack",
            external_account_id="U-shared",
            workspace_id="T1",
            status="connected",
        )

        with pytest.raises(IntegrityError):
            async with repo.session_factory() as session:
                session.add(
                    ChannelConnectionRow(
                        id="manual-duplicate-active",
                        owner_user_id="bob",
                        provider="slack",
                        external_account_id="U-shared",
                        workspace_id="T1",
                        status="connected",
                    )
                )
                await session.commit()

    @pytest.mark.anyio
    async def test_active_identity_unique_index_allows_revoked_rows(self, repo):
        # A revoked row must not occupy the active-identity slot, so a fresh
        # connected bind for the same identity is allowed afterwards.
        first = await repo.upsert_connection(
            owner_user_id="alice",
            provider="slack",
            external_account_id="U-shared",
            workspace_id="T1",
            status="connected",
        )
        await repo.disconnect_connection(connection_id=first["id"], owner_user_id="alice")

        second = await repo.upsert_connection(
            owner_user_id="bob",
            provider="slack",
            external_account_id="U-shared",
            workspace_id="T1",
            status="connected",
        )
        assert second["status"] == "connected"

    @pytest.mark.anyio
    async def test_concurrent_upserts_keep_single_active_owner(self, repo):
        import asyncio

        async def connect(owner: str):
            return await repo.upsert_connection(
                owner_user_id=owner,
                provider="slack",
                external_account_id="U-shared",
                workspace_id="T1",
                status="connected",
            )

        await asyncio.gather(connect("alice"), connect("bob"))

        async with repo.session_factory() as session:
            connected = (
                (
                    await session.execute(
                        select(ChannelConnectionRow).where(
                            ChannelConnectionRow.provider == "slack",
                            ChannelConnectionRow.external_account_id == "U-shared",
                            ChannelConnectionRow.workspace_id == "T1",
                            ChannelConnectionRow.status == "connected",
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(connected) == 1

    @pytest.mark.anyio
    async def test_credentials_are_encrypted_at_rest_and_decrypted_by_repository(self, repo):
        connection = await repo.upsert_connection(
            owner_user_id="alice",
            provider="slack",
            external_account_id="U-alice",
            workspace_id="T1",
        )
        expires_at = datetime.now(UTC) + timedelta(hours=1)

        await repo.store_credentials(
            connection["id"],
            access_token="xoxb-secret-access-token",
            refresh_token="secret-refresh-token",
            token_type="Bearer",
            expires_at=expires_at,
            extra={"bot_user_id": "B123"},
        )

        async with repo.session_factory() as session:
            row = (await session.execute(select(ChannelCredentialRow))).scalar_one()
            assert row.encrypted_access_token is not None
            assert "xoxb-secret-access-token" not in row.encrypted_access_token
            assert "secret-refresh-token" not in (row.encrypted_refresh_token or "")
            assert "B123" not in (row.encrypted_extra_json or "")

        credentials = await repo.get_credentials(connection["id"])

        assert credentials is not None
        assert credentials["access_token"] == "xoxb-secret-access-token"
        assert credentials["refresh_token"] == "secret-refresh-token"
        assert credentials["token_type"] == "Bearer"
        assert credentials["expires_at"] == expires_at
        assert credentials["extra"] == {"bot_user_id": "B123"}

    @pytest.mark.anyio
    async def test_get_credentials_returns_none_when_decryption_fails(self, repo, caplog):
        connection = await repo.upsert_connection(
            owner_user_id="alice",
            provider="slack",
            external_account_id="U-alice",
            workspace_id="T1",
        )
        await repo.store_credentials(connection["id"], access_token="xoxb-secret-access-token")
        wrong_key_repo = ChannelConnectionRepository(
            repo.session_factory,
            cipher=ChannelCredentialCipher.from_key("wrong-encryption-key"),
        )

        with caplog.at_level(logging.WARNING, logger="deerflow.persistence.channel_connections.sql"):
            credentials = await wrong_key_repo.get_credentials(connection["id"])

        assert credentials is None
        assert any("Unable to decrypt channel connection credentials" in record.message for record in caplog.records)

    @pytest.mark.anyio
    async def test_conversations_are_scoped_by_connection(self, repo):
        alice = await repo.upsert_connection(
            owner_user_id="alice",
            provider="slack",
            external_account_id="U-alice",
            workspace_id="T1",
        )
        bob = await repo.upsert_connection(
            owner_user_id="bob",
            provider="slack",
            external_account_id="U-bob",
            workspace_id="T1",
        )

        await repo.set_thread_id(
            connection_id=alice["id"],
            owner_user_id="alice",
            provider="slack",
            external_conversation_id="C-shared",
            external_topic_id="1710000000.000100",
            thread_id="thread-alice",
        )
        await repo.set_thread_id(
            connection_id=bob["id"],
            owner_user_id="bob",
            provider="slack",
            external_conversation_id="C-shared",
            external_topic_id="1710000000.000100",
            thread_id="thread-bob",
        )

        assert await repo.get_thread_id(alice["id"], "C-shared", "1710000000.000100") == "thread-alice"
        assert await repo.get_thread_id(bob["id"], "C-shared", "1710000000.000100") == "thread-bob"

    @pytest.mark.anyio
    async def test_disconnect_connection_revokes_owner_connection_and_removes_credentials(self, repo):
        connection = await repo.upsert_connection(
            owner_user_id="alice",
            provider="telegram",
            external_account_id="42",
        )
        await repo.store_credentials(connection["id"], access_token="secret-token")

        disconnected = await repo.disconnect_connection(
            connection_id=connection["id"],
            owner_user_id="alice",
        )

        assert disconnected is True
        async with repo.session_factory() as session:
            connection_row = await session.get(ChannelConnectionRow, connection["id"])
            credential_row = await session.get(ChannelCredentialRow, connection["id"])
        assert connection_row is not None
        assert connection_row.status == "revoked"
        assert credential_row is None
        assert (
            await repo.find_connection_by_external_identity(
                provider="telegram",
                external_account_id="42",
            )
            is None
        )

    @pytest.mark.anyio
    async def test_disconnect_connection_is_owner_scoped(self, repo):
        connection = await repo.upsert_connection(
            owner_user_id="alice",
            provider="telegram",
            external_account_id="42",
        )

        disconnected = await repo.disconnect_connection(
            connection_id=connection["id"],
            owner_user_id="bob",
        )

        assert disconnected is False
        assert (await repo.list_connections("alice"))[0]["status"] == "connected"

    @pytest.mark.anyio
    @pytest.mark.parametrize("repo", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize("revoke", ["connection", "provider", "transfer", "legacy_rebind"])
    async def test_binding_receipts_end_at_revocation_even_when_the_connection_id_is_reused(self, repo, revoke):
        expires_at = datetime.now(UTC) + timedelta(minutes=5)
        identity = {"provider": "slack", "external_account_id": "U1", "workspace_id": "T1"}

        async def bind(code, owner="alice", barrier=None):
            await repo.create_oauth_state(owner_user_id=owner, provider="slack", state=code, expires_at=expires_at)
            state = await repo.consume_oauth_state(provider="slack", state=code)
            if barrier is not None:
                await barrier.wait()
            connection = await repo.upsert_connection(owner_user_id=owner, **identity, capabilities={"messages": True}, binding_attempt_id=state["attempt_id"])
            assert connection["capabilities"] == {"messages": True}
            return state["attempt_id"], connection["id"]

        old, connection_id = await bind("first")
        lookup = {"owner_user_id": "alice", "provider": "slack"}
        assert await repo.get_binding_connection_id(**lookup, attempt_id=old) == connection_id
        assert await repo.get_binding_connection_id(**lookup, attempt_id=old, now=expires_at + timedelta(seconds=1)) is None
        if revoke in ("connection", "legacy_rebind"):
            await repo.disconnect_connection(owner_user_id="alice", connection_id=connection_id)
        elif revoke == "provider":
            await repo.disconnect_provider_connections(provider="slack")
        else:
            await bind("transferred", owner="bob")
        assert await repo.get_binding_connection_id(**lookup, attempt_id=old) is None
        if revoke == "legacy_rebind":
            # An older worker reuses the row and replaces provider metadata
            # and capabilities. Its upsert has no knowledge of binding receipts.
            async with repo.session_factory.begin() as session:
                row = await session.get(ChannelConnectionRow, connection_id)
                row.status = "connected"
                row.metadata_json = {"team_id": "T1"}
                row.capabilities_json = {}
            assert await repo.get_binding_connection_id(**lookup, attempt_id=old) is None

        barrier = asyncio.Barrier(2)
        fresh = await asyncio.gather(bind("again-1", barrier=barrier), bind("again-2", barrier=barrier))
        assert await repo.get_binding_connection_id(**lookup, attempt_id=old) is None
        for attempt_id, rebound_id in fresh:
            assert rebound_id == connection_id
            assert await repo.get_binding_connection_id(**lookup, attempt_id=attempt_id) == connection_id

    @pytest.mark.anyio
    async def test_binding_receipt_and_connection_commit_together(self, repo):
        await repo.create_oauth_state(owner_user_id="alice", provider="slack", state="code", expires_at=datetime.now(UTC) + timedelta(minutes=5))
        state = await repo.consume_oauth_state(provider="slack", state="code")
        assert await repo.get_binding_connection_id(owner_user_id="alice", provider="slack", attempt_id=state["attempt_id"]) is None
        async with repo.session_factory.begin() as session:
            await session.execute(text("CREATE TRIGGER fail_receipt BEFORE UPDATE ON channel_oauth_states BEGIN SELECT RAISE(ABORT, 'test receipt failure'); END"))

        with pytest.raises(IntegrityError, match="test receipt failure"):
            await repo.upsert_connection(owner_user_id="alice", provider="slack", external_account_id="U1", binding_attempt_id=state["attempt_id"])
        assert await repo.list_connections("alice") == []
        assert await repo.get_binding_connection_id(owner_user_id="alice", provider="slack", attempt_id=state["attempt_id"]) is None

    @pytest.mark.anyio
    @pytest.mark.parametrize("repo", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize(("provider", "workspace_id"), [("slack", "T1"), ("feishu", "oc_group")])
    async def test_failed_confirmation_rolls_back_the_code_and_ownership_transfer(self, repo, provider, workspace_id):
        from deerflow.persistence.engine import get_engine

        now = datetime.now(UTC)
        expires_at = now + timedelta(minutes=5)
        identity = {"provider": provider, "external_account_id": "U1", "workspace_id": workspace_id}
        await repo.create_oauth_state(owner_user_id="alice", provider=provider, state="first", expires_at=expires_at)
        alice = await repo.confirm_binding(**identity, state="first", platform_event_id="message-1")
        assert alice is not None
        await repo.store_credentials(alice.connection_id, access_token="previous-credential")
        display_metadata = {"notification_group_name": "Release team"} if provider == "feishu" else {}
        await repo.create_oauth_state(owner_user_id="bob", provider=provider, state="transfer", expires_at=expires_at, metadata=display_metadata)
        assert await repo.get_pending_binding_metadata(provider=provider, state="transfer") == display_metadata
        assert await repo.get_pending_binding_metadata(provider="discord", state="transfer") is None
        failure_count = 0

        def fail_connection_insert(_conn, _cursor, statement, _parameters, _context, _many):
            nonlocal failure_count
            if statement.startswith("INSERT INTO channel_connections "):
                failure_count += 1
                raise RuntimeError("test connection write failed")

        engine = get_engine().sync_engine
        event.listen(engine, "before_cursor_execute", fail_connection_insert)
        try:
            with pytest.raises(RuntimeError, match="test connection write failed"):
                await repo.confirm_binding(**identity, state="transfer", platform_event_id="message-2")
        finally:
            event.remove(engine, "before_cursor_execute", fail_connection_insert)
        assert failure_count == 1
        assert await repo.get_pending_binding_metadata(provider=provider, state="transfer") == display_metadata
        assert await repo.count_oauth_states(owner_user_id="bob", provider=provider, active_only=True) == 1
        assert await repo.list_connections("bob") == []
        assert (await repo.list_connections("alice"))[0]["status"] == "connected"
        assert (await repo.get_credentials(alice.connection_id))["access_token"] == "previous-credential"
        assert await repo.get_binding_connection_id(owner_user_id="alice", provider=provider, attempt_id=repo.hash_state("first")) == alice.connection_id
        assert await repo.get_binding_connection_id(owner_user_id="bob", provider=provider, attempt_id=repo.hash_state("transfer")) is None

        bob = await repo.confirm_binding(**identity, state="transfer", platform_event_id="message-2")
        assert bob is not None and bob.owner_user_id == "bob" and not bob.replayed
        assert await repo.get_pending_binding_metadata(provider=provider, state="transfer") is None
        assert await repo.count_oauth_states(owner_user_id="bob", provider=provider, active_only=True) == 0
        assert (await repo.list_connections("alice"))[0]["status"] == "revoked"
        assert await repo.get_credentials(alice.connection_id) is None
        assert await repo.get_binding_connection_id(owner_user_id="bob", provider=provider, attempt_id=repo.hash_state("transfer")) == bob.connection_id

    @pytest.mark.anyio
    @pytest.mark.parametrize("repo", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize("revoke", ["unlink", "transfer"])
    async def test_binding_replay_never_reactivates_a_revoked_connection(self, repo, revoke):
        now = datetime.now(UTC)
        expires_at = now + timedelta(minutes=5)
        identity = {"provider": "slack", "external_account_id": "U1", "workspace_id": "T1"}
        await repo.create_oauth_state(owner_user_id="alice", provider="slack", state="first", expires_at=expires_at)

        barrier = asyncio.Barrier(2)

        async def deliver(repository):
            await barrier.wait()
            return await repository.confirm_binding(**identity, state="first", platform_event_id="reply-1", now=now)

        peer = ChannelConnectionRepository(repo.session_factory)
        results = await asyncio.wait_for(asyncio.gather(deliver(repo), deliver(peer)), timeout=10)
        assert all(result is not None and result.owner_user_id == "alice" for result in results)
        assert sorted(result.replayed for result in results) == [False, True]
        [connection_id] = {result.connection_id for result in results}
        receipt = {"owner_user_id": "alice", "provider": "slack", "attempt_id": repo.hash_state("first")}
        assert await repo.get_binding_connection_id(**receipt) == connection_id
        # Another message, sender, or workspace cannot recover the replay receipt.
        for delivery in [
            {**identity, "platform_event_id": "other-message"},
            {**identity, "external_account_id": "U2", "platform_event_id": "reply-1"},
            {**identity, "workspace_id": "T2", "platform_event_id": "reply-1"},
            {**identity, "provider": "telegram", "platform_event_id": "reply-1"},
            identity,
        ]:
            assert await peer.confirm_binding(**delivery, state="first", now=now) is None

        if revoke == "unlink":
            await repo.disconnect_connection(owner_user_id="alice", connection_id=connection_id)
        else:
            await repo.create_oauth_state(owner_user_id="bob", provider="slack", state="second", expires_at=expires_at)
            bob = await repo.confirm_binding(**identity, state="second", platform_event_id="reply-2", now=now)
            assert bob is not None and bob.connection_id != connection_id
        revoked = await repo.list_connections("alice")
        assert len(revoked) == 1 and revoked[0]["status"] == "revoked"
        replay = await peer.confirm_binding(**identity, state="first", platform_event_id="reply-1", now=now)
        assert replay is not None and replay.replayed and replay.connection_id == connection_id
        assert await repo.list_connections("alice") == revoked
        if revoke == "transfer":
            assert (await repo.list_connections("bob"))[0]["status"] == "connected"
        assert await repo.get_binding_connection_id(**receipt) is None

        await repo.create_oauth_state(owner_user_id="alice", provider="slack", state="fresh", expires_at=expires_at)
        rebound = await peer.confirm_binding(**identity, state="fresh", platform_event_id="reply-3", now=now)
        assert rebound is not None and not rebound.replayed and rebound.connection_id == connection_id
        assert await repo.get_binding_connection_id(**receipt) is None
        assert await repo.get_binding_connection_id(**{**receipt, "attempt_id": repo.hash_state("fresh")}) == connection_id
        await repo.create_oauth_state(owner_user_id="bob", provider="slack", state="unused", expires_at=expires_at)
        for code, event_id in [("first", "reply-1"), ("unused", "reply-4")]:
            assert await peer.confirm_binding(**identity, state=code, platform_event_id=event_id, now=expires_at + timedelta(seconds=1)) is None

    @pytest.mark.anyio
    @pytest.mark.parametrize("repo", ["sqlite", "postgres"], indirect=True)
    async def test_confirmation_reuses_a_legacy_connection_without_workspace(self, repo):
        identity = {"provider": "discord", "external_account_id": "user-1", "workspace_id": None}
        existing = await repo.upsert_connection(owner_user_id="alice", **identity)
        await repo.create_oauth_state(owner_user_id="alice", provider="discord", state="code", expires_at=datetime.now(UTC) + timedelta(minutes=5))

        confirmed = await repo.confirm_binding(**identity, state="code", platform_event_id="message-1")
        assert confirmed is not None and confirmed.connection_id == existing["id"] and not confirmed.replayed
        replayed = await repo.confirm_binding(**{**identity, "workspace_id": ""}, state="code", platform_event_id="message-1")
        assert replayed is not None and replayed.connection_id == existing["id"] and replayed.replayed
        [row] = await repo.list_connections("alice")
        assert row["workspace_id"] is None
        assert await repo.get_binding_connection_id(owner_user_id="alice", provider="discord", attempt_id=repo.hash_state("code")) == existing["id"]

    @pytest.mark.anyio
    @pytest.mark.parametrize("repo", ["sqlite", "postgres"], indirect=True)
    async def test_confirmation_retries_the_whole_transaction_on_a_unique_conflict(self, repo, monkeypatch):
        expires_at = datetime.now(UTC) + timedelta(minutes=5)
        identity = {"provider": "telegram", "external_account_id": "42", "workspace_id": "100"}
        existing = await repo.upsert_connection(owner_user_id="alice", **identity)
        await repo.create_oauth_state(owner_user_id="bob", provider="telegram", state="transfer", expires_at=expires_at)
        allocations = []
        new_id = repo._new_id

        def collide_once():
            value = existing["id"] if not allocations else new_id()
            allocations.append(value)
            return value

        monkeypatch.setattr(repo, "_new_id", collide_once)
        result = await repo.confirm_binding(**identity, state="transfer", platform_event_id="message-1")
        # Each write allocates a connection ID and a receipt generation.
        assert len(allocations) == 4
        assert result is not None and result.connection_id == allocations[2]
        assert (await repo.list_connections("alice"))[0]["status"] == "revoked"
        assert await repo.get_binding_connection_id(owner_user_id="bob", provider="telegram", attempt_id=repo.hash_state("transfer")) == result.connection_id

    @pytest.mark.anyio
    async def test_consume_oauth_state_deletes_expired_states(self, repo):
        now = datetime.now(UTC)
        await repo.create_oauth_state(
            owner_user_id="alice",
            provider="slack",
            state="expired-state",
            expires_at=now - timedelta(minutes=1),
        )
        await repo.create_oauth_state(
            owner_user_id="alice",
            provider="slack",
            state="active-state",
            expires_at=now + timedelta(minutes=5),
        )

        consumed = await repo.consume_oauth_state(provider="slack", state="expired-state", now=now)

        assert consumed is None
        async with repo.session_factory() as session:
            states = (await session.execute(select(ChannelOAuthStateRow))).scalars().all()
        assert [state.state_hash for state in states] == [repo.hash_state("active-state")]

    @pytest.mark.anyio
    async def test_count_oauth_states_active_only_and_delete_expired(self, repo):
        now = datetime.now(UTC)
        await repo.create_oauth_state(
            owner_user_id="alice",
            provider="slack",
            state="expired-state",
            expires_at=now - timedelta(minutes=1),
        )
        await repo.create_oauth_state(
            owner_user_id="alice",
            provider="slack",
            state="active-state",
            expires_at=now + timedelta(minutes=5),
        )

        assert await repo.count_oauth_states(owner_user_id="alice", provider="slack", active_only=True, now=now) == 1
        assert await repo.delete_expired_oauth_states(now=now) == 1
        assert await repo.count_oauth_states(owner_user_id="alice", provider="slack") == 1
        # Pin that the surviving row is the active one (an inverted expiry
        # predicate would delete the active row, still return 1, and pass above).
        async with repo.session_factory() as session:
            survivors = (await session.execute(select(ChannelOAuthStateRow))).scalars().all()
        assert [row.state_hash for row in survivors] == [repo.hash_state("active-state")]

    @pytest.mark.anyio
    async def test_create_oauth_state_within_cap_enforces_pending_cap(self, repo):
        now = datetime.now(UTC)
        expires = now + timedelta(minutes=5)

        for i in range(3):
            inserted = await repo.create_oauth_state_within_cap(owner_user_id="alice", provider="slack", state=f"code-{i}", expires_at=expires, max_pending=3, now=now)
            assert inserted is True

        # Cap reached: the next issuance is rejected and nothing is inserted.
        assert await repo.create_oauth_state_within_cap(owner_user_id="alice", provider="slack", state="code-over", expires_at=expires, max_pending=3, now=now) is False
        assert await repo.count_oauth_states(owner_user_id="alice", provider="slack", active_only=True, now=now) == 3

        # Expired rows are pruned and free up capacity; a different owner is unaffected.
        assert await repo.create_oauth_state_within_cap(owner_user_id="bob", provider="slack", state="bob-1", expires_at=expires, max_pending=3, now=now) is True

    @pytest.mark.anyio
    async def test_create_oauth_state_within_cap_ignores_expired_rows(self, repo):
        now = datetime.now(UTC)
        # Three already-expired rows must not count against the cap.
        for i in range(3):
            await repo.create_oauth_state(owner_user_id="alice", provider="slack", state=f"old-{i}", expires_at=now - timedelta(minutes=1))

        inserted = await repo.create_oauth_state_within_cap(owner_user_id="alice", provider="slack", state="fresh", expires_at=now + timedelta(minutes=5), max_pending=3, now=now)
        assert inserted is True
        assert await repo.count_oauth_states(owner_user_id="alice", provider="slack", active_only=True, now=now) == 1

    @pytest.mark.anyio
    async def test_create_oauth_state_within_cap_does_not_leak_under_concurrency(self, repo):
        """Concurrent issuance for one owner cannot push past the cap (willem #1)."""
        import anyio

        now = datetime.now(UTC)
        expires = now + timedelta(minutes=5)
        results: list[bool] = []

        async def issue(state: str) -> None:
            results.append(await repo.create_oauth_state_within_cap(owner_user_id="alice", provider="slack", state=state, expires_at=expires, max_pending=3, now=now))

        async with anyio.create_task_group() as tg:
            for i in range(8):
                tg.start_soon(issue, f"code-{i}")

        assert sum(1 for ok in results if ok) == 3
        assert await repo.count_oauth_states(owner_user_id="alice", provider="slack", active_only=True, now=now) == 3

    @pytest.mark.anyio
    async def test_consume_oauth_state_is_one_time_even_under_concurrent_consumers(self, repo):
        import anyio

        now = datetime.now(UTC)
        await repo.create_oauth_state(
            owner_user_id="alice",
            provider="slack",
            state="bind-once",
            expires_at=now + timedelta(minutes=5),
        )

        results: list = []

        async def consume():
            results.append(await repo.consume_oauth_state(provider="slack", state="bind-once", now=now))

        async with anyio.create_task_group() as tg:
            tg.start_soon(consume)
            tg.start_soon(consume)

        consumed = [result for result in results if result is not None]
        assert len(consumed) == 1
        assert consumed[0]["owner_user_id"] == "alice"

    @pytest.mark.anyio
    async def test_set_thread_id_retries_as_update_when_concurrent_insert_wins(self, repo):
        """A losing conversation-binding INSERT retries as an UPDATE instead of raising IntegrityError."""
        connection = await repo.upsert_connection(owner_user_id="alice", provider="slack", external_account_id="U1", workspace_id="T1")
        binding = {
            "connection_id": connection["id"],
            "owner_user_id": "alice",
            "provider": "slack",
            "external_conversation_id": "C-race",
            "external_topic_id": "1700000000.000100",
        }
        await repo.set_thread_id(**binding, thread_id="thread-from-first-message")

        real_factory = repo.session_factory

        repo.session_factory, _ = miss_select_factory(real_factory)
        try:
            await repo.set_thread_id(**binding, thread_id="thread-from-new-command")
        finally:
            repo.session_factory = real_factory

        assert await repo.get_thread_id(connection["id"], "C-race", "1700000000.000100") == "thread-from-new-command"
        async with real_factory() as session:
            rows = (await session.execute(select(ChannelConversationRow).where(ChannelConversationRow.external_conversation_id == "C-race"))).scalars().all()
        assert len(rows) == 1

    @pytest.mark.anyio
    async def test_set_thread_id_raises_the_integrity_error_once_retries_are_exhausted(self, repo):
        """If every attempt still collides, the original IntegrityError propagates instead of being swallowed."""
        connection = await repo.upsert_connection(owner_user_id="alice", provider="slack", external_account_id="U1", workspace_id="T1")
        binding = {
            "connection_id": connection["id"],
            "owner_user_id": "alice",
            "provider": "slack",
            "external_conversation_id": "C-exhausted",
        }
        await repo.set_thread_id(**binding, thread_id="thread-original")

        real_factory = repo.session_factory
        repo.session_factory, sessions = miss_select_factory(real_factory, misses=None)
        try:
            with pytest.raises(IntegrityError, match="channel_conversations.connection_id"):
                await repo.set_thread_id(**binding, thread_id="thread-never-written")
        finally:
            repo.session_factory = real_factory

        assert [session.missed for session in sessions] == [_UPSERT_MAX_ATTEMPTS]
        assert await repo.get_thread_id(connection["id"], "C-exhausted") == "thread-original"

    @pytest.mark.anyio
    async def test_upsert_connection_retries_as_update_when_concurrent_insert_wins(self, repo):
        """A losing concurrent INSERT retries as an UPDATE instead of raising IntegrityError."""
        first = await repo.upsert_connection(
            owner_user_id="alice",
            provider="slack",
            external_account_id="U-race",
            workspace_id="T-race",
            status="pending",
        )

        real_factory = repo.session_factory

        repo.session_factory, _ = miss_select_factory(real_factory)
        try:
            second = await repo.upsert_connection(
                owner_user_id="alice",
                provider="slack",
                external_account_id="U-race",
                workspace_id="T-race",
                status="connected",
            )
        finally:
            repo.session_factory = real_factory

        assert second["id"] == first["id"]
        assert second["status"] == "connected"
        connections = await repo.list_connections("alice")
        assert len(connections) == 1
