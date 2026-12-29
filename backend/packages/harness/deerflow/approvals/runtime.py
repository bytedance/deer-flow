"""Host-owned bridge from isolated child loops to the Run's approval store."""

from __future__ import annotations

import asyncio
import copy
import time
from typing import NamedTuple
from uuid import uuid4

from deerflow.approvals.store import ApprovalConflict


class RecordedDecision(NamedTuple):
    """What recording a decision settled, and what the caller needs to know.

    ``decision`` is the decision that is in effect afterwards. It is the one
    the store holds, so it is authoritative when the write that was attempted
    lost a race against another writer.

    ``prior_authorization`` reports that an earlier authorization may already
    have taken effect, which happens when a checkpoint replays an approval
    that was answered before the tool result was saved.

    ``arguments`` are the arguments that belong to the decision in effect. An
    edit carries the arguments the human approved, so they are recovered with
    the decision rather than taken from the call that lost the race.
    """

    decision: str | None
    prior_authorization: bool
    arguments: dict | None = None


def _settled_decision(row):
    """The decision an approval row records, or None when it records none.

    A consumed row carries the decision it settled with. A decided row still
    has no decision of its own; its decision is the option the human picked.
    """
    if not row:
        return None
    if row.get("decision"):
        return row["decision"]
    recorded = (row.get("response") or {}).get("responses") or []
    for item in recorded:
        if isinstance(item, dict) and item.get("option_id"):
            return item["option_id"]
    return None


def _recovered_answer(row, plan):
    """The answer a row recorded for this call, and the arguments it carries.

    A recorded answer is authoritative, so the whole answer is recovered
    rather than only its option. An edit carries the arguments the human
    approved, and those are the arguments the call has to run with.

    Returns None when the row records no usable answer for this call.
    """
    if not row:
        return None
    recorded = (row.get("response") or {}).get("responses") or []
    for item in recorded:
        if not isinstance(item, dict):
            continue
        if item.get("request_id") != plan["request_id"] or item.get("tool_call_id") != plan["tool_call_id"]:
            continue
        option = item.get("option_id")
        if option not in ("approve", "approve_thread", "edit", "reject"):
            return None
        if option == "approve_thread" and "grant_allowed" in plan and not plan["grant_allowed"]:
            # The answer asks for a persistent grant on a call that does not
            # support one, so it is not an answer this call can honour.
            return None
        if option != "edit":
            return option, None
        args = item.get("args")
        return option, args if isinstance(args, dict) else None
    return None


class ApprovalRuntime:
    def __init__(self, store, *, scope, run_id, mode, timeout, record, journal=None, interactive=True):
        self.store = store
        self.scope = scope
        self.run_id = run_id
        self.mode = mode
        self.timeout = timeout
        self.record = record
        self.journal = journal
        self.loop = asyncio.get_running_loop()
        self.user_messages = []
        self.closed = False
        self.interactive = interactive

    def set_user_messages(self, messages):
        self.user_messages = list(messages)

    def child(self):
        # No RunJournal/SQL handle is exposed to the isolated loop. Even user
        # intent is copied at delegation, rather than mutated by child prompts.
        return ApprovalRuntimeProxy(self, self.mode, tuple(self.user_messages))

    def _check_active(self):
        if self.closed or self.record.ownership_lost or self.record.abort_event.is_set():
            raise ApprovalConflict("The originating run is no longer active")

    async def has_grant(self, fingerprint):
        self._check_active()
        return await self.store.has_grant(fingerprint, scope=self.scope)

    def _row(self, plan, *, kind, payload):
        return {
            "request_id": plan["request_id"],
            "user_id": self.scope[0],
            "thread_id": self.scope[1],
            "incarnation": self.scope[2],
            "run_id": self.run_id,
            "fingerprint": plan["fingerprint"],
            "kind": kind,
            "status": "pending",
            "decision": None,
            "payload": copy.deepcopy(payload),
            "response": None,
            "created_at": time.time(),
            "expires_at": time.time() + self.timeout if kind == "live" else None,
        }

    async def wait_for_decision(self, plan, payload):
        self._check_active()
        payload = {**payload, "transport": "live", "run_id": self.run_id}
        row = self._row(plan, kind="live", payload=payload)
        payload["expires_at"] = row["expires_at"]
        row["payload"] = payload
        await self.store.create(row)
        try:
            async with asyncio.timeout(self.timeout):
                while True:
                    self._check_active()
                    current = await self.store.get(plan["request_id"], scope=self.scope)
                    if current is None or current["status"] not in ("pending", "decided"):
                        raise ApprovalConflict("Approval was cancelled or expired")
                    if current["status"] == "decided":
                        return current["response"]
                    await asyncio.sleep(0.25)
        except (TimeoutError, ApprovalConflict):
            return await self._rejected_response(plan)
        except asyncio.CancelledError:
            from deerflow.utils.file_io import await_drained

            await await_drained(self.store.cancel_request(plan["request_id"], scope=self.scope))
            raise

    async def _rejected_response(self, plan):
        """Reject an approval nobody answered, unless an answer landed first.

        The deadline can pass while a human answer is being written, so the
        store is read again before a reject is synthesized. A recorded answer
        is returned instead, because it is the decision the human made.
        """
        try:
            current = await self.store.get(plan["request_id"], scope=self.scope)
        except Exception:
            current = None
        if current is not None and current["status"] == "decided" and current["response"]:
            return current["response"]
        return {"responses": [{"request_id": plan["request_id"], "tool_call_id": plan["tool_call_id"], "option_id": "reject"}]}

    async def record_decision(self, plan, decision, *, arguments=None):
        """Record a decision and report what it settled.

        The returned :class:`RecordedDecision` carries the decision that is in
        effect, which is the authoritative one when the approval was already
        settled, and whether an earlier authorization may have taken effect.
        """
        self._check_active()
        # Automatic outcomes retain only identifiers and assessment. Human
        # reviews retain the exact proposal, needed for inspecting/revoking a
        # thread grant. These records remain owner-scoped and thread-deletable.
        payload = {key: plan[key] for key in ("tool_name", "mode", "reason")}
        if "review" in plan:
            payload["review"] = copy.deepcopy(plan["review"])
        if decision in ("approve", "approve_thread", "edit", "reject"):
            payload.update(arguments=arguments if arguments is not None else plan["args"], source=plan["descriptor"]["source"])
        row = await self.store.get(plan["request_id"], scope=self.scope)
        if row is None:
            await self.store.create(self._row(plan, kind="audit", payload=payload))
        # A checkpoint can replay the same approval after authorization but
        # before the tool result was saved. Keep this evidence across repeated
        # rejections, without retaining a usable thread grant.
        prior_authorization = False
        if decision == "reject" and row is not None and row["kind"] == "audit":
            prior_authorization = row["decision"] in ("approve", "approve_thread", "edit", "allow") or (row["response"] or {}).get("prior_authorization") is True
        response = {**(row["response"] or {}), "prior_authorization": True} if prior_authorization else None
        effective_arguments = arguments
        try:
            settled = await self.store.finish(plan["request_id"], scope=self.scope, decision=decision, response=response)
        except ApprovalConflict:
            # The approval was settled by another writer, or a human answer
            # landed after this call read the row. The answer that is recorded
            # is the authoritative one, so it is recovered whole and consumed
            # here, before the caller acts on it. Leaving it as `decided`
            # would let the run teardown cancel it, which would destroy a
            # thread grant that is already in effect.
            current = await self.store.get(plan["request_id"], scope=self.scope)
            if current is None or current["status"] not in ("pending", "decided", "consumed"):
                # The request is no longer active at all, e.g. it was revoked
                # or cancelled. That is not a lost race, and the caller has to
                # see it.
                raise
            recovered = _recovered_answer(current, plan)
            if recovered is None:
                settled = _settled_decision(current)
                if settled is None:
                    raise
                if settled == "edit":
                    # The edit was decided by a write for another call, so the
                    # arguments that belong to it are not known here. They are
                    # not this call's arguments either, so no arguments are
                    # reported and the caller refuses the operation.
                    effective_arguments = None
            else:
                settled, effective_arguments = recovered
                # Consume the answer that is in effect. The write is refused
                # when another writer settled the row differently, so the
                # decision that is in effect is still the one reported.
                try:
                    settled = await self.store.finish(plan["request_id"], scope=self.scope, decision=settled, response=current["response"])
                except ApprovalConflict:
                    latest = await self.store.get(plan["request_id"], scope=self.scope)
                    if latest is None or latest["status"] not in ("pending", "decided", "consumed"):
                        raise
                    settled = _settled_decision(latest)
                    if settled is None:
                        raise
                    # The decision in effect is now the one another writer
                    # settled with, so the arguments that belong to it have to
                    # be recovered from that row as well. The arguments
                    # recovered above belong to the answer this call read, and
                    # they do not belong to this decision. When they cannot
                    # be recovered, no arguments are reported and the caller
                    # refuses the operation rather than running it with
                    # arguments that belong to another decision.
                    recovered = _recovered_answer(latest, plan)
                    effective_arguments = recovered[1] if recovered is not None else None
        if self.journal is not None:
            self.journal.record_middleware(
                "tool_approval", name="ToolApprovalMiddleware", hook="wrap_tool_call", action=settled, changes={"request_id": plan["request_id"], "tool_call_id": plan["tool_call_id"], "tool_name": plan["tool_name"], "mode": plan["mode"]}
            )
        return RecordedDecision(decision=settled, prior_authorization=prior_authorization, arguments=effective_arguments)

    async def record_usage(self, response, model_name):
        if self.journal is None:
            return
        usage = getattr(response, "usage_metadata", None) or {}

        def tokens(key):
            value = usage.get(key)
            return value if type(value) is int and value >= 0 else 0

        input_tokens, output_tokens = tokens("input_tokens"), tokens("output_tokens")
        metadata = getattr(response, "response_metadata", None) or {}
        self.journal.record_external_llm_usage_records(
            [
                {
                    "source_run_id": f"tool-approval:{uuid4().hex}",
                    "caller": "middleware:tool_approval",
                    "model_name": metadata.get("model_name") or metadata.get("model") or model_name,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": tokens("total_tokens") or input_tokens + output_tokens,
                    "count_call": 1,
                    "usage_missing": int(not usage),
                }
            ]
        )

    async def close(self):
        self.closed = True
        try:
            await self.store.cancel_run(self.run_id, scope=self.scope)
        finally:
            self.journal = None
            self.user_messages = []


class ApprovalRuntimeProxy:
    def __init__(self, parent, mode, user_messages):
        self._parent = parent
        self.mode = mode
        self.user_messages = list(user_messages)
        self.interactive = parent.interactive

    async def _call(self, method, *args, **kwargs):
        parent = self._parent
        if parent.closed or parent.loop.is_closed():
            raise ApprovalConflict("The parent approval channel is closed")
        coroutine = getattr(parent, method)(*args, **kwargs)
        if asyncio.get_running_loop() is parent.loop:
            return await coroutine
        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, parent.loop)
        except BaseException:
            coroutine.close()
            raise
        return await asyncio.wrap_future(future)

    async def has_grant(self, fingerprint):
        return await self._call("has_grant", fingerprint)

    async def wait_for_decision(self, plan, payload):
        return await self._call("wait_for_decision", plan, payload)

    async def record_decision(self, plan, decision, *, arguments=None):
        return await self._call("record_decision", plan, decision, arguments=arguments)

    async def record_usage(self, response, model_name):
        # Snapshot only normalized usage before crossing the loop boundary.
        from types import SimpleNamespace

        snapshot = SimpleNamespace(usage_metadata=copy.deepcopy(getattr(response, "usage_metadata", None)), response_metadata=copy.deepcopy(getattr(response, "response_metadata", None)))
        return await self._call("record_usage", snapshot, model_name)
