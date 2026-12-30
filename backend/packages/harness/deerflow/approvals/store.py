"""Short approval transactions, independent of an active Agent event loop."""

from __future__ import annotations

import asyncio
import copy
import time
from typing import NamedTuple

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from deerflow.persistence.tool_approvals.model import ToolApprovalRow


class ApprovalConflict(ValueError):
    pass


class ApprovalIdentityMismatch(ApprovalConflict):
    """The recorded answer belongs to another request or another tool call.

    An answer is bound to the request and the tool call it was given for.
    When the answer a row records is for a different call, it cannot
    authorize this one, so the caller is told instead of running an
    operation that nobody answered.
    """


class SettledApproval(NamedTuple):
    """The outcome of a terminal write.

    ``decision`` is the decision that is in effect afterwards.

    ``settled_here`` reports that this call performed the transition to the
    terminal state. A call that finds the approval already settled did not
    settle it, so the operation it refers to may already have taken effect
    and must not run again.

    ``row`` is the row as it stands after the write, so the answer it records
    can be recovered without reading it back.
    """

    decision: str
    settled_here: bool
    row: dict


class ApprovalStore:
    """SQL when configured, memory for deliberately ephemeral deployments.

    Decisions use compare-and-set so concurrent browser tabs cannot replace an
    accepted answer. Every read and write requires the full owner/thread scope.
    """

    def __init__(self, session_factory=None):
        self.sf = session_factory
        self.rows: dict[str, dict] = {}
        self.lock = asyncio.Lock()

    async def create(self, row: dict) -> None:
        row = copy.deepcopy(row)
        if self.sf is None:
            async with self.lock:
                existing = self.rows.get(row["request_id"])
                if existing is None:
                    self.rows[row["request_id"]] = row
                    return
        else:
            async with self.sf() as session:
                session.add(ToolApprovalRow(**row))
                try:
                    await session.commit()
                    return
                except IntegrityError:
                    await session.rollback()
            existing = await self.get(row["request_id"], scope=(row["user_id"], row["thread_id"], row["incarnation"]))
        if existing is None or any(existing[key] != row[key] for key in ("user_id", "thread_id", "incarnation", "fingerprint", "kind")):
            raise ApprovalConflict("Approval identity changed")

    @staticmethod
    def _scope(scope):
        owner, thread, incarnation = scope
        return (ToolApprovalRow.user_id == owner, ToolApprovalRow.thread_id == thread, ToolApprovalRow.incarnation == incarnation)

    @staticmethod
    def _matches(row, scope):
        return tuple(row[key] for key in ("user_id", "thread_id", "incarnation")) == tuple(scope)

    async def get(self, request_id: str, *, scope) -> dict | None:
        if self.sf is None:
            row = self.rows.get(request_id)
            return copy.deepcopy(row) if row is not None and self._matches(row, scope) else None
        async with self.sf() as session:
            row = await session.scalar(select(ToolApprovalRow).where(ToolApprovalRow.request_id == request_id, *self._scope(scope)))
            return row.to_dict() if row else None

    async def list(self, *, scope, status: str | None = None, grants=False, limit=64) -> list[dict]:
        if self.sf is None:
            rows = [copy.deepcopy(row) for row in self.rows.values() if self._matches(row, scope)]
            rows = [row for row in rows if (status is None or row["status"] == status) and (not grants or (row["decision"] == "approve_thread" and row["status"] == "consumed"))]
            return sorted(rows, key=lambda row: row["created_at"], reverse=True)[:limit]
        stmt = select(ToolApprovalRow).where(*self._scope(scope))
        if status:
            stmt = stmt.where(ToolApprovalRow.status == status)
        if grants:
            stmt = stmt.where(ToolApprovalRow.decision == "approve_thread", ToolApprovalRow.status == "consumed")
        async with self.sf() as session:
            rows = (await session.scalars(stmt.order_by(ToolApprovalRow.created_at.desc()).limit(limit))).all()
            return [row.to_dict() for row in rows]

    async def has_grant(self, fingerprint, *, scope) -> bool:
        if self.sf is None:
            return any(self._matches(row, scope) and row["fingerprint"] == fingerprint and row["decision"] == "approve_thread" and row["status"] == "consumed" for row in self.rows.values())
        async with self.sf() as session:
            return bool(
                await session.scalar(select(ToolApprovalRow.request_id).where(*self._scope(scope), ToolApprovalRow.fingerprint == fingerprint, ToolApprovalRow.decision == "approve_thread", ToolApprovalRow.status == "consumed").limit(1))
            )

    async def decide(self, request_id, response, *, scope, fingerprint) -> None:
        """Idempotent for the identical answer; conflicting answers are rejected."""
        now = time.time()
        if self.sf is None:
            async with self.lock:
                row = self.rows.get(request_id)
                if row is not None and self._matches(row, scope) and row["fingerprint"] == fingerprint and row["status"] == "pending" and (row["expires_at"] is None or row["expires_at"] > now):
                    row.update(status="decided", response=copy.deepcopy(response))
                    return
        else:
            async with self.sf() as session:
                result = await session.execute(
                    update(ToolApprovalRow)
                    .where(
                        *self._scope(scope),
                        ToolApprovalRow.request_id == request_id,
                        ToolApprovalRow.fingerprint == fingerprint,
                        ToolApprovalRow.status == "pending",
                        (ToolApprovalRow.expires_at.is_(None) | (ToolApprovalRow.expires_at > now)),
                    )
                    .values(status="decided", response=copy.deepcopy(response))
                )
                await session.commit()
                if result.rowcount == 1:
                    return
        row = await self.get(request_id, scope=scope)
        if row is None or row["fingerprint"] != fingerprint or row["status"] not in ("decided", "consumed") or row["response"] != response:
            raise ApprovalConflict("Approval expired, was cancelled, or already has a different answer")

    @staticmethod
    def _terminal_values(row, *, decision, response, resolve=None):
        """The terminal values for an observed row, or None when it is already terminal.

        A recorded human answer is authoritative, so a decided row may only be
        consumed with the answer that was recorded for it. A consumed row is
        terminal: the same decision is idempotent, a different one is refused.

        An audit row is different. It records an automatic outcome rather than
        a human answer, so a replayed rejection may settle it with a different
        decision, which is how the row stops carrying a usable thread grant.
        The evidence that an earlier authorization happened is kept by adding
        it to the recorded response, so a later read still sees it.
        """
        if resolve is not None:
            decision = resolve(row, decision)
        if row["kind"] == "audit":
            values = {"status": "consumed", "decision": decision}
            if response is not None:
                # Evidence is added to the recorded response; a recorded answer
                # is never replaced by it.
                merged = {**(row["response"] or {}), **copy.deepcopy(response)}
                values["response"] = merged
            return values
        if row["status"] == "consumed":
            if row["decision"] != decision or (response is not None and row["response"] != response):
                raise ApprovalConflict("Approval already settled with a different decision")
            return None
        if row["status"] == "decided":
            recorded = (row["response"] or {}).get("responses") or []
            options = {item.get("option_id") for item in recorded if isinstance(item, dict)}
            if options and decision not in options:
                raise ApprovalConflict("Approval already has a different answer")
            if response is not None and row["response"] is not None and row["response"] != response:
                raise ApprovalConflict("Approval already has a different answer")
        values = {"status": "consumed", "decision": decision}
        if response is not None:
            values["response"] = copy.deepcopy(response)
        return values

    async def finish(self, request_id, *, scope, decision, response=None, resolve=None) -> SettledApproval:
        """Compare-and-set the terminal state of an approval.

        A pending request may be consumed, and a decided request may be
        consumed with the answer that was recorded for it. A terminal write
        never replaces a recorded answer with a different decision, and it
        never changes an already-effective decision.

        The result reports whether this call moved the approval into its
        terminal state. A call that finds the approval already settled reports
        ``settled_here`` as false, so the caller can tell a write it won from
        a replay of a write that already happened. The operation a replay
        refers to may already have taken effect, so it must not run again.

        If supplied, resolve is a synchronous, side-effect-free decision
        function evaluated against the same row used for each CAS attempt.
        """
        if self.sf is None:
            async with self.lock:
                row = self.rows.get(request_id)
                if row is None or not self._matches(row, scope) or row["status"] not in ("pending", "decided", "consumed"):
                    raise ApprovalConflict("Approval is no longer active")
                values = self._terminal_values(row, decision=decision, response=response, resolve=resolve)
                if values is None:
                    return SettledApproval(decision=row["decision"], settled_here=False, row=copy.deepcopy(row))
                settled_here = row["status"] != "consumed"
                row.update(**values)
                return SettledApproval(decision=row["decision"], settled_here=settled_here, row=copy.deepcopy(row))
        for _ in range(3):
            row = await self.get(request_id, scope=scope)
            if row is None or row["status"] not in ("pending", "decided", "consumed"):
                raise ApprovalConflict("Approval is no longer active")
            values = self._terminal_values(row, decision=decision, response=response, resolve=resolve)
            if values is None:
                return SettledApproval(decision=row["decision"], settled_here=False, row=row)
            settled_here = row["status"] != "consumed"
            # The status is part of the comparison, so a write that raced with
            # a decision or another terminal write matches nothing and is
            # re-evaluated against the state that actually landed.
            async with self.sf() as session:
                result = await session.execute(update(ToolApprovalRow).where(*self._scope(scope), ToolApprovalRow.request_id == request_id, ToolApprovalRow.status == row["status"]).values(**values))
                await session.commit()
                if result.rowcount == 1:
                    return SettledApproval(decision=values["decision"], settled_here=settled_here, row={**row, **values})
        raise ApprovalConflict("Approval was settled by another writer")

    async def cancel_run(self, run_id, *, scope):
        if self.sf is None:
            async with self.lock:
                for row in self.rows.values():
                    if self._matches(row, scope) and row["run_id"] == run_id and row["kind"] == "live" and row["status"] in ("pending", "decided"):
                        row["status"] = "cancelled"
            return
        async with self.sf() as session:
            await session.execute(update(ToolApprovalRow).where(*self._scope(scope), ToolApprovalRow.run_id == run_id, ToolApprovalRow.kind == "live", ToolApprovalRow.status.in_(("pending", "decided"))).values(status="cancelled"))
            await session.commit()

    async def cancel_request(self, request_id, *, scope):
        if self.sf is None:
            async with self.lock:
                row = self.rows.get(request_id)
                if row is not None and self._matches(row, scope) and row["status"] in ("pending", "decided"):
                    row["status"] = "cancelled"
            return
        async with self.sf() as session:
            await session.execute(update(ToolApprovalRow).where(*self._scope(scope), ToolApprovalRow.request_id == request_id, ToolApprovalRow.status.in_(("pending", "decided"))).values(status="cancelled"))
            await session.commit()

    async def revoke(self, *, scope):
        if self.sf is None:
            async with self.lock:
                for row in self.rows.values():
                    if self._matches(row, scope) and row["decision"] == "approve_thread":
                        row["status"] = "revoked"
            return
        async with self.sf() as session:
            await session.execute(update(ToolApprovalRow).where(*self._scope(scope), ToolApprovalRow.decision == "approve_thread").values(status="revoked"))
            await session.commit()

    async def delete_thread(self, thread_id, *, user_id):
        if self.sf is None:
            async with self.lock:
                self.rows = {key: row for key, row in self.rows.items() if row["thread_id"] != thread_id or row["user_id"] != user_id}
            return
        async with self.sf() as session:
            await session.execute(delete(ToolApprovalRow).where(ToolApprovalRow.thread_id == thread_id, ToolApprovalRow.user_id == user_id))
            await session.commit()
