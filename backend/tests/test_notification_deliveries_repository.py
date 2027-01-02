"""Tests for the scheduled-task notification delivery outbox (issue #4254).

The outbox is the durable queue between scheduled-task completion and IM
delivery: the completion hook only enqueues, a separate delivery worker
claims and sends. Execution status and delivery status stay independent.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.channels.message_bus import MessageBus
from app.channels.wecom import WeComChannel
from app.scheduler.notification_delivery import NotificationDeliveryWorker
from deerflow.persistence.notification_deliveries import NotificationDeliveryRepository, NotificationDeliveryRow
from deerflow.persistence.notification_deliveries.sql import (
    _CHANNEL_PARK_MAX_AGE,
    _CHANNEL_PARK_MAX_ATTEMPTS,
)


@pytest.fixture
async def repo(tmp_path):
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine

    url = f"sqlite+aiosqlite:///{tmp_path / 'deliveries.db'}"
    await init_engine("sqlite", url=url, sqlite_dir=str(tmp_path))
    try:
        yield NotificationDeliveryRepository(get_session_factory())
    finally:
        await close_engine()


def _enqueue_kwargs(**overrides):
    kwargs = {
        "task_id": "task-1",
        "task_run_id": "run-1",
        "event": "run_completed",
        "provider": "wecom",
        "target": "GaoZhiChao",
        "owner_user_id": "alice",
        "payload": {"summary": "daily report ready"},
    }
    kwargs.update(overrides)
    return kwargs


class TestNotificationDeliveryRepository:
    @pytest.mark.anyio
    async def test_enqueue_creates_pending_delivery(self, repo):
        delivery = await repo.enqueue(**_enqueue_kwargs())

        assert delivery["status"] == "pending"
        assert delivery["attempts"] == 0
        assert delivery["provider"] == "wecom"
        assert delivery["target"] == "GaoZhiChao"
        assert delivery["payload"] == {"summary": "daily report ready"}

    @pytest.mark.anyio
    async def test_enqueue_is_idempotent_per_run_event_target(self, repo):
        # (task_run_id, event, provider, target) is the idempotency key the
        # issue design calls for: a retried completion hook must not enqueue
        # a second notification for the same outcome.
        first = await repo.enqueue(**_enqueue_kwargs())
        second = await repo.enqueue(**_enqueue_kwargs(payload={"summary": "different"}))

        assert second["id"] == first["id"]
        assert second["payload"] == {"summary": "daily report ready"}
        claimed = await repo.claim_due_deliveries(now=datetime.now(UTC), limit=10)
        assert len(claimed) == 1

    @pytest.mark.anyio
    async def test_enqueue_allows_distinct_events_and_targets(self, repo):
        await repo.enqueue(**_enqueue_kwargs())
        await repo.enqueue(**_enqueue_kwargs(event="run_failed"))
        await repo.enqueue(**_enqueue_kwargs(target="bob"))

        claimed = await repo.claim_due_deliveries(now=datetime.now(UTC), limit=10)
        assert len(claimed) == 3

    @pytest.mark.anyio
    async def test_claim_returns_only_due_pending_rows(self, repo):
        due = await repo.enqueue(**_enqueue_kwargs(task_run_id="run-due"))
        await repo.enqueue(**_enqueue_kwargs(task_run_id="run-future", available_at=datetime.now(UTC) + timedelta(hours=1)))

        claimed = await repo.claim_due_deliveries(now=datetime.now(UTC), limit=10)

        assert [row["id"] for row in claimed] == [due["id"]]

    @pytest.mark.anyio
    async def test_claim_marks_rows_in_flight_so_second_claim_is_empty(self, repo):
        await repo.enqueue(**_enqueue_kwargs())

        first = await repo.claim_due_deliveries(now=datetime.now(UTC), limit=10)
        second = await repo.claim_due_deliveries(now=datetime.now(UTC), limit=10)

        assert len(first) == 1
        assert second == []

    @pytest.mark.anyio
    async def test_claim_leaves_excluded_providers_pending_for_their_lease_holder(self, repo):
        # Under the IM leader lease an instance that does not hold a provider's
        # transport leaves its rows to the holder instead of claiming and parking them.
        await repo.enqueue(**_enqueue_kwargs(provider="wecom"))
        await repo.enqueue(**_enqueue_kwargs(provider="feishu", target="ou_owner"))

        claimed = await repo.claim_due_deliveries(now=datetime.now(UTC), limit=10, exclude_providers=frozenset({"wecom"}))
        assert [row["provider"] for row in claimed] == ["feishu"]
        holder = await repo.claim_due_deliveries(now=datetime.now(UTC), limit=10)
        assert [(row["provider"], row["status"]) for row in holder] == [("wecom", "sending")]

    @pytest.mark.anyio
    async def test_claim_respects_limit(self, repo):
        for index in range(3):
            await repo.enqueue(**_enqueue_kwargs(task_run_id=f"run-{index}"))

        claimed = await repo.claim_due_deliveries(now=datetime.now(UTC), limit=2)

        assert len(claimed) == 2

    @pytest.mark.anyio
    @pytest.mark.parametrize("rival_action", ["claim", "retry", "park"])
    async def test_claim_excludes_rows_claimed_or_rescheduled_by_another_worker(self, repo, rival_action):
        """A rival can claim and even reschedule a row between our SELECT and UPDATE."""
        now = datetime.now(UTC)
        first = await repo.enqueue(**_enqueue_kwargs(task_run_id="run-first", available_at=now - timedelta(seconds=1)))
        other = await repo.enqueue(**_enqueue_kwargs(task_run_id="run-other", available_at=now))

        real_factory = repo.session_factory
        rival_row = None

        async def _run_rival():
            nonlocal rival_row
            (rival_row,) = await repo.claim_due_deliveries(now=now, limit=1)
            if rival_action != "claim":
                rival_row = await repo.mark_failed(rival_row["id"], claim_token=rival_row["claim_token"], count_attempt=rival_action == "retry")

        class _InterceptSession:
            """Fires the rival claim right after the first SELECT of the
            intercepted claim transaction."""

            def __init__(self, session):
                self._session = session

            async def __aenter__(self):
                await self._session.__aenter__()
                return self

            async def __aexit__(self, *exc_info):
                return await self._session.__aexit__(*exc_info)

            async def execute(self, stmt, *args, **kwargs):
                result = await self._session.execute(stmt, *args, **kwargs)
                if rival_row is None and getattr(stmt, "is_select", False):
                    await _run_rival()
                return result

            def __getattr__(self, name):
                return getattr(self._session, name)

        racing_repo = NotificationDeliveryRepository(lambda: _InterceptSession(real_factory()))
        claimed = await racing_repo.claim_due_deliveries(now=now, limit=10)

        assert rival_row is not None and rival_row["id"] == first["id"]
        assert [row["id"] for row in claimed] == [other["id"]]
        if rival_action != "claim":
            retry_at = rival_row["available_at"].replace(tzinfo=UTC)
            assert await repo.claim_due_deliveries(now=retry_at - timedelta(microseconds=1), limit=1) == []
            (retry,) = await repo.claim_due_deliveries(now=retry_at, limit=1)
            assert retry["id"] == first["id"]
            assert (retry["attempts"], retry["parked_attempts"]) == ((1, 0) if rival_action == "retry" else (0, 1))

    @pytest.mark.anyio
    async def test_claim_stamps_updated_at_for_stale_detection(self, repo):
        """Claim must write ``updated_at`` explicitly: a Core UPDATE does not
        fire ORM ``onupdate``, and the stale-``sending`` recovery measures
        its timeout from the moment the row was claimed."""
        await repo.enqueue(**_enqueue_kwargs(), available_at=datetime.now(UTC) - timedelta(hours=2))
        claim_at = datetime.now(UTC)

        claimed = await repo.claim_due_deliveries(now=claim_at, limit=1)

        updated_at = claimed[0]["updated_at"]
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=UTC)
        assert abs((updated_at - claim_at).total_seconds()) < 1

    @pytest.mark.anyio
    async def test_reset_stale_sending_rows_flips_back_only_timed_out_rows(self, repo):
        """A row claimed then orphaned (crash between claim and the final
        status write) must become claimable again once the timeout passes --
        otherwise it sits in ``sending`` forever."""
        stuck = await repo.enqueue(**_enqueue_kwargs(task_run_id="run-stuck"))
        await repo.claim_due_deliveries(now=datetime.now(UTC), limit=1)

        # Freshly claimed rows are not stale yet.
        assert await repo.reset_stale_sending_rows(now=datetime.now(UTC), timeout=timedelta(minutes=10)) == 0

        assert await repo.reset_stale_sending_rows(now=datetime.now(UTC) + timedelta(minutes=11), timeout=timedelta(minutes=10)) == 1

        async with repo.session_factory() as session:
            recovered = await session.get(NotificationDeliveryRow, stuck["id"])
            assert recovered is not None
            assert recovered.claim_token is None

        reclaimed = await repo.claim_due_deliveries(now=datetime.now(UTC) + timedelta(minutes=11), limit=1)
        assert [row["id"] for row in reclaimed] == [stuck["id"]]

    @pytest.mark.anyio
    async def test_reset_stale_sending_rows_ignores_terminal_and_pending_rows(self, repo):
        await repo.enqueue(**_enqueue_kwargs(task_run_id="run-sent"))
        await repo.enqueue(**_enqueue_kwargs(task_run_id="run-pending"))
        claimed = await repo.claim_due_deliveries(now=datetime.now(UTC), limit=1)
        await repo.mark_sent(claimed[0]["id"], claim_token=claimed[0]["claim_token"])

        reset = await repo.reset_stale_sending_rows(now=datetime.now(UTC) + timedelta(hours=1), timeout=timedelta(minutes=10))

        assert reset == 0

    @pytest.mark.anyio
    async def test_mark_sent_finalises_delivery(self, repo):
        delivery = await repo.enqueue(**_enqueue_kwargs())

        claimed = (await repo.claim_due_deliveries(now=datetime.now(UTC), limit=1))[0]
        updated = await repo.mark_sent(delivery["id"], claim_token=claimed["claim_token"])

        assert updated["status"] == "sent"
        assert updated["sent_at"] is not None

    @pytest.mark.anyio
    async def test_mark_failed_reschedules_with_backoff_while_retries_remain(self, repo):
        delivery = await repo.enqueue(**_enqueue_kwargs())
        before = datetime.now(UTC)

        claimed = (await repo.claim_due_deliveries(now=datetime.now(UTC), limit=1))[0]
        updated = await repo.mark_failed(delivery["id"], claim_token=claimed["claim_token"], error="wecom: rate limited")

        assert updated["status"] == "pending"
        assert updated["attempts"] == 1
        assert updated["last_error"] == "wecom: rate limited"
        retry_at = updated["available_at"]
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        assert retry_at > before

    @pytest.mark.anyio
    async def test_mark_failed_terminal_finalises_at_once_whatever_the_budget(self, repo):
        # Used when the delivery can never become valid again (the owner
        # disconnected the target): no backoff, no parking, budget untouched.
        delivery = await repo.enqueue(**_enqueue_kwargs())

        claimed = (await repo.claim_due_deliveries(now=datetime.now(UTC), limit=1))[0]
        updated = await repo.mark_failed(delivery["id"], claim_token=claimed["claim_token"], error="target is no longer connected", terminal=True)

        assert updated["status"] == "failed"
        assert updated["attempts"] == 0
        assert updated["parked_attempts"] == 0
        assert updated["last_error"] == "target is no longer connected"
        assert await repo.claim_due_deliveries(now=datetime.now(UTC) + timedelta(days=2), limit=10) == []

    @pytest.mark.anyio
    async def test_terminal_states_are_sticky(self, repo):
        # A late write from a crash handler or a stale claimant must neither
        # reopen a finished row nor relabel it.
        dropped = await repo.enqueue(**_enqueue_kwargs())
        dropped_claim = (await repo.claim_due_deliveries(now=datetime.now(UTC), limit=1))[0]
        await repo.mark_failed(dropped["id"], claim_token=dropped_claim["claim_token"], error="target is no longer connected", terminal=True)
        after_late_failure = await repo.mark_failed(dropped["id"], claim_token=dropped_claim["claim_token"], error="delivery crashed before completion")
        after_late_sent = await repo.mark_sent(dropped["id"], claim_token=dropped_claim["claim_token"])
        assert after_late_failure["status"] == "failed"
        assert after_late_sent["status"] == "failed"
        assert after_late_sent["last_error"] == "target is no longer connected"
        assert after_late_sent["attempts"] == 0

        sent = await repo.enqueue(**_enqueue_kwargs(target="other-target"))
        sent_claim = (await repo.claim_due_deliveries(now=datetime.now(UTC), limit=1))[0]
        await repo.mark_sent(sent["id"], claim_token=sent_claim["claim_token"])
        after_late_failure = await repo.mark_failed(sent["id"], claim_token=sent_claim["claim_token"], error="late failure", count_attempt=False)
        assert after_late_failure["status"] == "sent"
        assert after_late_failure["last_error"] is None

    @pytest.mark.anyio
    @pytest.mark.parametrize("retry", [False, True])
    async def test_cancelled_send_dependency_leaves_only_that_delivery_for_stale_recovery(self, repo, monkeypatch, retry):
        targets = {"alice", "bob", "carol", "dave"}
        for target in targets:
            await repo.enqueue(**_enqueue_kwargs(target=target))
        started = []
        delivered = []
        next_poll = asyncio.Event()

        async def fail_send():
            raise ConnectionError("transport failed")

        class Transport:
            async def send_message(self, chatid, body):
                started.append(chatid)
                if retry and len(started) == 1:
                    # A failed TaskGroup can leave a cancellation request on its parent.
                    async with asyncio.TaskGroup() as group:
                        group.create_task(fail_send())
                if chatid == started[0]:
                    ack = asyncio.get_running_loop().create_future()
                    ack.cancel()
                    await ack
                delivered.append(chatid)
                if len(delivered) == 3:
                    next_poll.set()
                return {"errcode": 0}

        channel = WeComChannel(bus=MessageBus(), config={})
        channel._ws_client = Transport()
        channel._running = channel._ws_transport_up = True
        monkeypatch.setattr(channel, "_outbound_retry_delay", lambda *_: 0)
        # Three rows in the first batch, one more only reachable on the next poll.
        worker = NotificationDeliveryWorker(delivery_repo=repo, resolve_channel=lambda _: channel, batch_size=3, poll_interval_seconds=0)
        await worker.start()
        try:
            await asyncio.wait_for(next_poll.wait(), timeout=5)
            assert not worker._task.done()
        finally:
            await worker.stop()

        assert started == [started[0]] * (2 if retry else 1) + delivered
        assert set(delivered) == targets - {started[0]}
        now = datetime.now(UTC)
        assert await repo.claim_due_deliveries(now=now, limit=10) == []
        later = now + timedelta(minutes=11)
        assert await repo.reset_stale_sending_rows(now=later, timeout=timedelta(minutes=10)) == 1
        recovered = await repo.claim_due_deliveries(now=later, limit=10)
        assert [row["target"] for row in recovered] == [started[0]]

    @pytest.mark.anyio
    async def test_cancelled_worker_releases_only_unstarted_deliveries(self, repo):
        targets = {"alice", "bob", "carol", "dave"}
        for target in targets:
            await repo.enqueue(**_enqueue_kwargs(target=target))
        now = datetime.now(UTC)
        started = []
        sending = asyncio.Event()

        class Channel:
            async def send_notification_for_owner(self, *, owner_user_id, target, text_markdown):
                started.append(target)
                if len(started) == 2:
                    sending.set()
                    await asyncio.Event().wait()

        worker = NotificationDeliveryWorker(delivery_repo=repo, resolve_channel=lambda _: Channel())
        poll = asyncio.create_task(worker.run_once(now=now))
        try:
            await asyncio.wait_for(sending.wait(), timeout=5)
        finally:
            poll.cancel()
            with pytest.raises(asyncio.CancelledError):
                await poll

        # A peer can pick up untouched rows immediately. The interrupted send still has an unknown outcome.
        claimed = await repo.claim_due_deliveries(now=now, limit=10)
        assert {row["target"] for row in claimed} == targets - set(started)
        assert all(row["attempts"] == row["parked_attempts"] == 0 for row in claimed)
        for row in claimed:
            await repo.mark_sent(row["id"], claim_token=row["claim_token"])
        later = now + timedelta(minutes=11)
        assert await repo.reset_stale_sending_rows(now=later, timeout=timedelta(minutes=10)) == 1
        recovered = await repo.claim_due_deliveries(now=later, limit=10)
        assert [row["target"] for row in recovered] == [started[1]]

    @pytest.mark.anyio
    async def test_release_bounds_sqlite_writer_wait_and_restores_busy_timeout(self, repo):
        from sqlalchemy.exc import OperationalError

        from deerflow.persistence.engine import get_engine

        await repo.enqueue(**_enqueue_kwargs())
        now = datetime.now(UTC)
        (row,) = await repo.claim_due_deliveries(now=now, limit=1)
        claims = [(row["id"], row["claim_token"])]
        engine = get_engine()
        # Keep the writer checked out so the cleanup and both checks reuse the other connection.
        async with engine.connect() as writer:
            await writer.exec_driver_sql("BEGIN IMMEDIATE")
            async with engine.connect() as conn:
                await conn.exec_driver_sql("PRAGMA busy_timeout = 4000")
                conn.info["cleanup_connection"] = True

            with pytest.raises(OperationalError, match="database is locked"):
                await asyncio.wait_for(repo.release_unstarted_deliveries(claims), timeout=2)
            async with engine.connect() as conn:
                assert conn.info["cleanup_connection"]
                assert (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar_one() == 4000
            assert await repo.is_active_claim(row["id"], claim_token=row["claim_token"])

            await writer.rollback()
            await repo.release_unstarted_deliveries(claims)
            async with engine.connect() as conn:
                assert conn.info["cleanup_connection"]
                assert (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar_one() == 4000
            (reclaimed,) = await repo.claim_due_deliveries(now=now, limit=1)
            assert reclaimed["id"] == row["id"]

    @pytest.mark.anyio
    async def test_stale_worker_cannot_finalize_delivery_after_reclaim(self, repo):
        """A recovered delivery must reject writes from its previous claim.

        Worker A claims the row, then its sending lease is recovered after a
        timeout. Worker B claims the same row. A late failure from Worker A
        must not rewrite B's active claim or consume another retry attempt.
        """
        claimed_a = await repo.enqueue(**_enqueue_kwargs())
        first_claimed = await repo.claim_due_deliveries(now=datetime.now(UTC), limit=1)
        assert first_claimed[0]["id"] == claimed_a["id"]

        recovery_time = datetime.now(UTC) + timedelta(minutes=11)
        assert (
            await repo.reset_stale_sending_rows(
                now=recovery_time,
                timeout=timedelta(minutes=10),
            )
            == 1
        )

        second_claimed = await repo.claim_due_deliveries(now=recovery_time, limit=1)
        assert second_claimed[0]["id"] == claimed_a["id"]

        await repo.release_unstarted_deliveries([(claimed_a["id"], first_claimed[0]["claim_token"])])
        assert await repo.is_active_claim(claimed_a["id"], claim_token=second_claimed[0]["claim_token"])

        late_result = await repo.mark_failed(
            first_claimed[0]["id"],
            claim_token=first_claimed[0]["claim_token"],
            error="late result from stale worker",
        )

        assert late_result["status"] == "sending"
        assert late_result["attempts"] == 0
        assert late_result["last_error"] is None
        late_terminal = await repo.mark_failed(
            first_claimed[0]["id"],
            claim_token=first_claimed[0]["claim_token"],
            error="late terminal result from stale worker",
            terminal=True,
        )
        assert late_terminal["status"] == "sending"
        assert late_terminal["last_error"] is None
        late_sent = await repo.mark_sent(
            first_claimed[0]["id"],
            claim_token=first_claimed[0]["claim_token"],
        )
        assert late_sent["status"] == "sending"
        assert late_sent["sent_at"] is None
        assert await repo.claim_due_deliveries(now=datetime.now(UTC) + timedelta(days=2), limit=10) == []

    @pytest.mark.anyio
    async def test_mark_failed_exhausts_retries(self, repo):
        delivery = await repo.enqueue(**_enqueue_kwargs())

        updated = None
        for _ in range(delivery["max_attempts"]):
            claimed = await repo.claim_due_deliveries(now=datetime.now(UTC) + timedelta(days=1), limit=1)
            assert len(claimed) == 1
            updated = await repo.mark_failed(claimed[0]["id"], claim_token=claimed[0]["claim_token"], error="boom")

        assert updated["status"] == "failed"
        # A failed (exhausted) row is never claimed again.
        assert await repo.claim_due_deliveries(now=datetime.now(UTC) + timedelta(days=1), limit=1) == []

    @pytest.mark.anyio
    async def test_mark_failed_without_counting_attempt_preserves_budget_until_park_cap(self, repo):
        """Channel-down failures are parked, not counted: the row keeps its
        full retry budget until parking expires, then settles to failed."""
        delivery = await repo.enqueue(**_enqueue_kwargs())
        before = datetime.now(UTC)

        claimed = (await repo.claim_due_deliveries(now=datetime.now(UTC), limit=1))[0]
        updated = await repo.mark_failed(delivery["id"], claim_token=claimed["claim_token"], error="channel 'wecom' is not running", count_attempt=False)

        assert updated["status"] == "pending"
        assert updated["attempts"] == 0
        assert updated["parked_attempts"] == 1
        retry_at = updated["available_at"]
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        assert retry_at >= before + timedelta(minutes=10)

        for _ in range(_CHANNEL_PARK_MAX_ATTEMPTS - 1):
            claimed = (await repo.claim_due_deliveries(now=datetime.now(UTC) + timedelta(days=1), limit=1))[0]
            updated = await repo.mark_failed(claimed["id"], claim_token=claimed["claim_token"], error="channel still down", count_attempt=False)
            assert updated["status"] == "pending"
            assert updated["attempts"] == 0

        claimed = (await repo.claim_due_deliveries(now=datetime.now(UTC) + timedelta(days=1), limit=1))[0]
        updated = await repo.mark_failed(claimed["id"], claim_token=claimed["claim_token"], error="channel still down", count_attempt=False)
        assert updated["status"] == "failed"
        assert updated["attempts"] == 0

    @pytest.mark.anyio
    async def test_mark_failed_parking_expires_by_row_age(self, repo):
        delivery = await repo.enqueue(**_enqueue_kwargs())
        async with repo.session_factory() as session:
            row = await session.get(NotificationDeliveryRow, delivery["id"])
            row.created_at = datetime.now(UTC) - _CHANNEL_PARK_MAX_AGE - timedelta(minutes=1)
            await session.commit()

        claimed = (await repo.claim_due_deliveries(now=datetime.now(UTC), limit=1))[0]
        updated = await repo.mark_failed(delivery["id"], claim_token=claimed["claim_token"], error="channel 'wecom' is not running", count_attempt=False)

        assert updated["status"] == "failed"
        assert updated["attempts"] == 0

    @pytest.mark.anyio
    async def test_unique_constraint_rejects_manual_duplicate(self, repo):
        from sqlalchemy.exc import IntegrityError

        await repo.enqueue(**_enqueue_kwargs())
        with pytest.raises(IntegrityError):
            async with repo.session_factory() as session:
                session.add(
                    NotificationDeliveryRow(
                        id="manual-duplicate",
                        task_id="task-1",
                        task_run_id="run-1",
                        event="run_completed",
                        provider="wecom",
                        target="GaoZhiChao",
                        owner_user_id="alice",
                    )
                )
                await session.commit()
