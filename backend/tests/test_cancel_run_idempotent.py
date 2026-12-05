"""Tests for idempotent run cancellation (issue #3055).

RunManager.cancel() returns True when a run is already interrupted so that
a second cancel request from the same worker is treated as a no-op success
(202) rather than a conflict (409).  Both the POST cancel endpoint and the
POST stream endpoint share this behaviour through the same cancel() call.

The idempotency guarantee is scoped to the accepted cancel action: a
rollback request on a run already cancelled with interrupt is a different
request, not a retry, and must be rejected (409) instead of silently
dropped.  Interrupt requests stay idempotent for any cancelled run, and
rollback retries stay idempotent while a rollback is finalizing.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from _router_auth_helpers import make_authed_test_app
from fastapi.testclient import TestClient

from app.gateway.routers import thread_runs
from deerflow.config.run_ownership_config import RunOwnershipConfig
from deerflow.runtime import CancelOutcome, RunManager, RunStatus
from deerflow.runtime.runs.store.memory import MemoryRunStore
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge

THREAD_ID = "thread-cancel-test"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_app(mgr: RunManager) -> TestClient:
    app = make_authed_test_app()
    app.include_router(thread_runs.router)
    app.state.run_manager = mgr
    app.state.stream_bridge = MemoryStreamBridge()
    return TestClient(app, raise_server_exceptions=False)


def _create_interrupted_run(mgr: RunManager) -> str:
    """Create a run and cancel it, returning its run_id."""

    async def _setup():
        record = await mgr.create(THREAD_ID)
        await mgr.set_status(record.run_id, RunStatus.running)
        await mgr.cancel(record.run_id)
        return record.run_id

    return asyncio.run(_setup())


# ---------------------------------------------------------------------------
# RunManager.cancel() unit tests
# ---------------------------------------------------------------------------


class TestRunManagerCancelIdempotency:
    def test_cancel_returns_cancelled_for_already_interrupted_run(self):
        """cancel() must return CancelledOutcome.cancelled when the run is already interrupted."""

        async def run():
            mgr = RunManager()
            record = await mgr.create(THREAD_ID)
            await mgr.set_status(record.run_id, RunStatus.running)
            first = await mgr.cancel(record.run_id)
            assert first == CancelOutcome.cancelled
            second = await mgr.cancel(record.run_id)
            assert second == CancelOutcome.cancelled  # idempotent

        asyncio.run(run())

    def test_cancel_returns_not_cancellable_for_successful_run(self):
        """cancel() must return not_cancellable for runs that completed successfully."""

        async def run():
            mgr = RunManager()
            record = await mgr.create(THREAD_ID)
            await mgr.set_status(record.run_id, RunStatus.running)
            await mgr.set_status(record.run_id, RunStatus.success)
            result = await mgr.cancel(record.run_id)
            assert result == CancelOutcome.not_cancellable

        asyncio.run(run())

    def test_cancel_returns_not_active_locally_for_unknown_run(self):
        async def run():
            mgr = RunManager()
            result = await mgr.cancel("nonexistent-run-id")
            assert result == CancelOutcome.not_active_locally

        asyncio.run(run())


# ---------------------------------------------------------------------------
# POST /cancel endpoint — idempotent 202
# ---------------------------------------------------------------------------


class TestCancelRunEndpointIdempotency:
    def test_double_cancel_returns_202_not_409(self):
        """Second cancel on an already-interrupted run must return 202, not 409."""
        mgr = RunManager()
        run_id = _create_interrupted_run(mgr)
        client = _make_app(mgr)

        resp = client.post(f"/api/threads/{THREAD_ID}/runs/{run_id}/cancel")
        assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.text}"

    def test_cancel_unknown_run_returns_404(self):
        mgr = RunManager()
        client = _make_app(mgr)
        resp = client.post(f"/api/threads/{THREAD_ID}/runs/no-such-run/cancel")
        assert resp.status_code == 404

    def test_cancel_successful_run_returns_409(self):
        """Successfully-completed runs cannot be cancelled — must return 409."""

        async def _setup():
            mgr = RunManager()
            record = await mgr.create(THREAD_ID)
            await mgr.set_status(record.run_id, RunStatus.running)
            await mgr.set_status(record.run_id, RunStatus.success)
            return mgr, record.run_id

        mgr, run_id = asyncio.run(_setup())
        client = _make_app(mgr)
        resp = client.post(f"/api/threads/{THREAD_ID}/runs/{run_id}/cancel")
        assert resp.status_code == 409


# ---------------------------------------------------------------------------
# POST /{thread_id}/runs/{run_id}/stream (stream_existing_run) — idempotent cancel
# ---------------------------------------------------------------------------


class TestStreamExistingRunIdempotentCancel:
    def test_stream_cancel_already_interrupted_returns_not_409(self):
        """stream_existing_run with action=interrupt on an already-interrupted run
        must not raise 409 — the idempotent cancel path streams the shutdown."""
        mgr = RunManager()
        run_id = _create_interrupted_run(mgr)
        client = _make_app(mgr)

        resp = client.post(
            f"/api/threads/{THREAD_ID}/runs/{run_id}/stream",
            params={"action": "interrupt"},
        )
        assert resp.status_code == 200, f"Idempotent stream cancel must stream, got {resp.status_code}: {resp.text}"
        assert resp.headers["content-type"].startswith("text/event-stream")


# ---------------------------------------------------------------------------
# Cross-action requests — rollback after an accepted interrupt is not a retry
# ---------------------------------------------------------------------------


class TestCrossActionCancelAfterInterrupt:
    def test_rollback_after_interrupt_is_not_cancellable(self):
        """A rollback request on an interrupt-cancelled run must be rejected,
        not silently swallowed by the idempotent-cancel shortcut."""

        async def run():
            mgr = RunManager()
            record = await mgr.create(THREAD_ID)
            await mgr.set_status(record.run_id, RunStatus.running)
            assert await mgr.cancel(record.run_id) == CancelOutcome.cancelled
            result = await mgr.cancel(record.run_id, action="rollback")
            assert result == CancelOutcome.not_cancellable
            # The rejected request must not mutate the accepted cancellation.
            assert record.status == RunStatus.interrupted
            assert record.abort_action == "interrupt"
            assert record.error is None
            assert not record.rollback_finalization_pending

        asyncio.run(run())

    def test_interrupt_after_rollback_accepted_stays_idempotent(self):
        """Interrupt is satisfied by any accepted cancellation, including a
        rollback still finalizing — the Stop button must keep working."""

        async def run():
            mgr = RunManager()
            record = await mgr.create(THREAD_ID)
            await mgr.set_status(record.run_id, RunStatus.running)
            assert await mgr.cancel(record.run_id, action="rollback") == CancelOutcome.cancelled
            assert record.abort_action == "rollback"
            assert await mgr.cancel(record.run_id) == CancelOutcome.cancelled
            assert await mgr.cancel(record.run_id, action="rollback") == CancelOutcome.cancelled
            assert record.abort_action == "rollback"

        asyncio.run(run())

    def test_cancel_rollback_after_interrupt_returns_409_with_detail(self):
        mgr = RunManager()
        run_id = _create_interrupted_run(mgr)
        client = _make_app(mgr)

        resp = client.post(
            f"/api/threads/{THREAD_ID}/runs/{run_id}/cancel",
            params={"action": "rollback"},
        )
        assert resp.status_code == 409, f"Expected 409, got {resp.status_code}: {resp.text}"
        detail = resp.json()["detail"]
        assert "without an accepted rollback" in detail
        assert "action=interrupt" not in detail  # no false attribution

    def test_cancel_interrupt_after_interrupt_still_202_with_action(self):
        """The #3055 guarantee holds for explicit same-action retries too."""
        mgr = RunManager()
        run_id = _create_interrupted_run(mgr)
        client = _make_app(mgr)

        resp = client.post(
            f"/api/threads/{THREAD_ID}/runs/{run_id}/cancel",
            params={"action": "interrupt"},
        )
        assert resp.status_code == 202, f"Expected 202, got {resp.status_code}: {resp.text}"

    def test_stream_rollback_after_interrupt_returns_409(self):
        """The POST stream join shares cancel() and must reject the same way."""
        mgr = RunManager()
        run_id = _create_interrupted_run(mgr)
        client = _make_app(mgr)

        resp = client.post(
            f"/api/threads/{THREAD_ID}/runs/{run_id}/stream",
            params={"action": "rollback"},
        )
        assert resp.status_code == 409, f"Expected 409, got {resp.status_code}: {resp.text}"
        detail = resp.json()["detail"]
        assert "without an accepted rollback" in detail


# ---------------------------------------------------------------------------
# Cross-action requests — durable deployments (heartbeat + store)
# ---------------------------------------------------------------------------


def _make_durable_manager(store, worker_id: str) -> RunManager:
    return RunManager(
        store=store,
        worker_id=worker_id,
        run_ownership_config=RunOwnershipConfig(
            lease_seconds=30,
            grace_seconds=10,
            heartbeat_enabled=True,
        ),
    )


class TestCrossActionCancelDurable:
    def test_owner_rollback_after_interrupt_is_rejected_through_durable_path(self):
        """On a heartbeat+store owner the rejected rollback must also leave
        the durable first action untouched (local check precedes the CAS)."""
        store = MemoryRunStore()

        async def run():
            owner = _make_durable_manager(store, "worker-a")
            record = await owner.create_or_reject(THREAD_ID)
            await owner.set_status(record.run_id, RunStatus.running)
            assert await owner.cancel(record.run_id) == CancelOutcome.cancelled
            assert await owner.cancel(record.run_id, action="rollback") == CancelOutcome.not_cancellable
            stored = await store.get(record.run_id)
            assert stored["status"] == "interrupted"
            assert stored["cancel_action"] == "interrupt"

        asyncio.run(run())

    def test_store_only_rollback_returns_409_without_false_attribution(self):
        """A peer HTTP request on a shutdown-style row (cancel_action NULL)
        must 409 with a detail that does not claim an interrupt request."""
        store = MemoryRunStore()

        async def setup():
            valid_lease = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
            await store.put(
                "run-shutdown-http",
                thread_id=THREAD_ID,
                status="interrupted",
                created_at=datetime.now(UTC).isoformat(),
                owner_worker_id="other-worker",
                lease_expires_at=valid_lease,
            )

        asyncio.run(setup())
        peer = _make_durable_manager(store, "worker-b")
        client = _make_app(peer)

        resp = client.post(
            f"/api/threads/{THREAD_ID}/runs/run-shutdown-http/cancel",
            params={"action": "rollback"},
        )
        assert resp.status_code == 409, f"Expected 409, got {resp.status_code}: {resp.text}"
        detail = resp.json()["detail"]
        assert "without an accepted rollback" in detail
        assert "action=interrupt" not in detail

    def test_rollback_after_interrupt_409_even_with_wait(self):
        """wait=true must not turn the cross-action rejection into a success."""
        mgr = RunManager()
        run_id = _create_interrupted_run(mgr)
        client = _make_app(mgr)

        resp = client.post(
            f"/api/threads/{THREAD_ID}/runs/{run_id}/cancel",
            params={"action": "rollback", "wait": "true"},
        )
        assert resp.status_code == 409, f"Expected 409, got {resp.status_code}: {resp.text}"

    def test_interrupt_retry_with_wait_on_done_task_returns_204(self):
        """A same-action retry with wait=true keeps the documented 204 path
        when the cancelled worker task is still attached (production shape)."""
        mgr = RunManager()

        async def setup():
            record = await mgr.create(THREAD_ID)
            await mgr.set_status(record.run_id, RunStatus.running)
            # start_run attaches the worker task; cancel() cancels it.
            record.task = asyncio.create_task(asyncio.sleep(3600))
            assert await mgr.cancel(record.run_id) == CancelOutcome.cancelled
            try:
                await record.task
            except asyncio.CancelledError:
                pass
            return record.run_id

        run_id = asyncio.run(setup())
        client = _make_app(mgr)

        resp = client.post(
            f"/api/threads/{THREAD_ID}/runs/{run_id}/cancel",
            params={"action": "interrupt", "wait": "true"},
        )
        assert resp.status_code == 204, f"Expected 204, got {resp.status_code}: {resp.text}"


class TestRollbackRetryRequiresLiveExecutor:
    """A rollback recorded on an interrupted row stays retry-accepted only
    while an executor can still finish it. Terminal rows are never reclaimed,
    so an expired or absent lease means the acceptance would be phantom."""

    def test_rollback_retry_on_expired_lease_row_is_rejected(self):
        store = MemoryRunStore()

        async def run():
            expired = (datetime.now(UTC) - timedelta(seconds=100)).isoformat()
            await store.put(
                "run-dead-owner",
                thread_id=THREAD_ID,
                status="interrupted",
                created_at=datetime.now(UTC).isoformat(),
                owner_worker_id="dead-worker",
                lease_expires_at=expired,
            )
            store._runs["run-dead-owner"]["cancel_action"] = "rollback"
            peer = _make_durable_manager(store, "worker-b")
            assert await peer.cancel("run-dead-owner", action="rollback") == CancelOutcome.not_cancellable
            # Interrupt stays idempotent regardless of executor liveness.
            assert await peer.cancel("run-dead-owner") == CancelOutcome.requested

        asyncio.run(run())

    def test_rollback_retry_on_null_lease_row_is_rejected(self):
        store = MemoryRunStore()

        async def run():
            await store.put(
                "run-no-lease",
                thread_id=THREAD_ID,
                status="interrupted",
                created_at=datetime.now(UTC).isoformat(),
                owner_worker_id="gone-worker",
                lease_expires_at=None,
            )
            store._runs["run-no-lease"]["cancel_action"] = "rollback"
            peer = _make_durable_manager(store, "worker-b")
            assert await peer.cancel("run-no-lease", action="rollback") == CancelOutcome.not_cancellable

        asyncio.run(run())

    def test_rollback_retry_with_live_lease_stays_accepted(self):
        """The floor and ceiling hold together: the same recorded rollback is
        accepted while the owner's lease is live and rejected once it lapses."""
        store = MemoryRunStore()

        async def run():
            live = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
            await store.put(
                "run-live-owner",
                thread_id=THREAD_ID,
                status="interrupted",
                created_at=datetime.now(UTC).isoformat(),
                owner_worker_id="alive-worker",
                lease_expires_at=live,
            )
            store._runs["run-live-owner"]["cancel_action"] = "rollback"
            peer = _make_durable_manager(store, "worker-b")
            assert await peer.cancel("run-live-owner", action="rollback") == CancelOutcome.requested
            # The owner's lease lapses with the rollback still uncommitted.
            store._runs["run-live-owner"]["lease_expires_at"] = (datetime.now(UTC) - timedelta(seconds=100)).isoformat()
            assert await peer.cancel("run-live-owner", action="rollback") == CancelOutcome.not_cancellable

        asyncio.run(run())

    def test_http_detail_distinguishes_dead_executor_from_never_accepted(self):
        """The 409 detail must not tell the client a durably accepted rollback
        was never accepted: with the executor's lease lapsed, both POST cancel
        and POST stream say the rollback is no longer available, while a row
        without a recorded rollback keeps the never-accepted wording."""
        store = MemoryRunStore()

        async def setup():
            expired = (datetime.now(UTC) - timedelta(seconds=100)).isoformat()
            for run_id, action in (("run-dead-rollback", "rollback"), ("run-dead-interrupt", None)):
                await store.put(
                    run_id,
                    thread_id=THREAD_ID,
                    status="interrupted",
                    created_at=datetime.now(UTC).isoformat(),
                    owner_worker_id="dead-worker",
                    lease_expires_at=expired,
                )
                if action is not None:
                    store._runs[run_id]["cancel_action"] = action

        asyncio.run(setup())
        peer = _make_durable_manager(store, "worker-b")
        client = _make_app(peer)

        for route in ("cancel", "stream"):
            resp = client.post(f"/api/threads/{THREAD_ID}/runs/run-dead-rollback/{route}", params={"action": "rollback"})
            assert resp.status_code == 409, f"{route}: expected 409, got {resp.status_code}: {resp.text}"
            detail = resp.json()["detail"]
            assert "accepted rollback" in detail and "no longer available" in detail, detail
            assert "without an accepted rollback" not in detail, detail

            resp = client.post(f"/api/threads/{THREAD_ID}/runs/run-dead-interrupt/{route}", params={"action": "rollback"})
            assert resp.status_code == 409
            assert "without an accepted rollback" in resp.json()["detail"]

    def test_accepted_rollback_recheck_stays_bounded_and_logs_failure(self, caplog):
        """The accepted-rollback re-read on the 409 path must not hang the
        rejection under store pressure: a read slower than the bound (or a
        failing one) falls back to False and the failure is logged. Exercised
        on the helper directly — cancel() itself has pre-existing unbounded
        store reads outside this change's scope."""
        import logging
        import time

        store = MemoryRunStore()

        async def run():
            expired = (datetime.now(UTC) - timedelta(seconds=100)).isoformat()
            await store.put(
                "run-slow-recheck",
                thread_id=THREAD_ID,
                status="interrupted",
                created_at=datetime.now(UTC).isoformat(),
                owner_worker_id="dead-worker",
                lease_expires_at=expired,
            )
            store._runs["run-slow-recheck"]["cancel_action"] = "rollback"
            peer = _make_durable_manager(store, "worker-b")
            record = await peer.get("run-slow-recheck")
            assert record is not None and record.store_only

            async def slow_get(run_id, **kwargs):
                await asyncio.sleep(30)
                return await MemoryRunStore.get(store, run_id, **kwargs)

            store.get = slow_get
            started = time.monotonic()
            assert await thread_runs._rollback_was_accepted(peer, record) is False
            elapsed = time.monotonic() - started
            assert elapsed < 5.0, f"the recheck hung on an unbounded read ({elapsed:.2f}s)"

            async def raising_get(run_id, **kwargs):
                raise RuntimeError("store down")

            store.get = raising_get
            assert await thread_runs._rollback_was_accepted(peer, record) is False

        with caplog.at_level(logging.WARNING, logger="app.gateway.routers.thread_runs"):
            asyncio.run(run())
        assert caplog.text.count("classify the rejected rollback retry") == 2, caplog.text

    def test_http_detail_keeps_generic_wording_for_live_executor(self):
        """A rejection caused by cancel()'s own transient store failure must
        not claim the executor is dead: the row's lease is live, the very
        next retry succeeds, so the detail keeps the generic wording."""
        store = MemoryRunStore()

        async def setup():
            live = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
            await store.put(
                "run-live-transient",
                thread_id=THREAD_ID,
                status="interrupted",
                created_at=datetime.now(UTC).isoformat(),
                owner_worker_id="alive-worker",
                lease_expires_at=live,
            )
            store._runs["run-live-transient"]["cancel_action"] = "rollback"

        asyncio.run(setup())
        peer = _make_durable_manager(store, "worker-b")
        client = _make_app(peer)

        original_get = store.get
        calls = 0

        async def flaky_get(run_id, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                # Hydration succeeds; cancel()'s own read fails transiently
                # (outcome unknown -> 409); the detail re-read succeeds.
                raise RuntimeError("transient store failure")
            return await original_get(run_id, **kwargs)

        store.get = flaky_get
        resp = client.post(f"/api/threads/{THREAD_ID}/runs/run-live-transient/cancel", params={"action": "rollback"})
        assert resp.status_code == 409, resp.text
        detail = resp.json()["detail"]
        assert "no longer alive" not in detail and "no longer available" not in detail, f"live executor declared dead: {detail}"

        store.get = original_get
        retry = client.post(f"/api/threads/{THREAD_ID}/runs/run-live-transient/cancel", params={"action": "rollback"})
        assert retry.status_code == 202, f"the retry the detail declared impossible succeeded: {retry.status_code}"
