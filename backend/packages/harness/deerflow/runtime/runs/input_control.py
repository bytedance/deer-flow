"""Run-owned input delivery and native task supervision; no model polling."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from deerflow.runtime.checkpoint_state import CheckpointStateAccessor
from deerflow.utils.messages import SUBAGENT_RESULT_MESSAGE_NAME, find_tool_dispatch_message_id

from .inputs import GRAPH_INVOCATION_KEY, RunInputs
from .schemas import GOAL_RUN_HARD_STOP_REASONS

logger = logging.getLogger(__name__)

ChildKey = str | tuple[str, str]


def _child_key(call_id: str, dispatch_message_id: str | None = None) -> ChildKey:
    return (dispatch_message_id, call_id) if dispatch_message_id else call_id


def _child_call_id(key: ChildKey) -> str:
    return key[1] if isinstance(key, tuple) else key


def _receipt_message_id(run_id: str, dispatch_id: str | None, call_id: str) -> str:
    return "run-input-result-" + json.dumps([run_id, dispatch_id, call_id], separators=(",", ":"), ensure_ascii=False)


class ChildInputGate:
    def __init__(self, *, can_queue=True):
        self.result_id = str(uuid4())
        self.can_queue = can_queue
        self.closed = False
        self.resume = threading.Event()
        self.resume.set()
        self.paused = threading.Event()
        self._lock = threading.Lock()
        self._instructions: list[str] = []
        # A new steer can arrive while a previous one still holds this child.
        self.pending_steer = False
        self._held_by_steer = False

    def pause_for_pending_steer(self) -> None:
        with self._lock:
            if not self.closed:
                self.pending_steer = True
                self.resume.clear()

    def resolve_steer(self, *, delivered: bool) -> None:
        with self._lock:
            if self.closed:
                return
            self.pending_steer = False
            if delivered:
                self._held_by_steer = True
                self.resume.clear()
            elif not self._held_by_steer:
                self.resume.set()

    async def boundary(self):
        try:
            while True:
                with self._lock:
                    if self.resume.is_set():
                        text = "\n".join(self._instructions)
                        self._instructions.clear()
                        break
                    self.paused.set()
                await asyncio.sleep(0.05)
        finally:
            self.paused.clear()
        if text:
            return {"messages": [HumanMessage(content=text, additional_kwargs={"hide_from_ui": True, "untrusted_input": True})]}
        return None

    def release(self, instructions: str = "", *, stopping: bool = False) -> bool:
        with self._lock:
            accepted = not self.closed
            if instructions and accepted:
                self._instructions.append(instructions)
            # Continue can run alongside the tool that noticed the next steer.
            self._held_by_steer = False
            if stopping:
                self.pending_steer = False
            if not self.pending_steer:
                self.resume.set()
            return accepted

    def close(self):
        with self._lock:
            self.closed = True
            self.resume.set()

    async def finish(self, stop_reason=None):
        if stop_reason in GOAL_RUN_HARD_STOP_REASONS:
            self.close()
            return None
        while True:
            update = await self.boundary()
            if update is not None:
                return {**update, "jump_to": "model"}
            with self._lock:
                if not self._instructions and self.resume.is_set():
                    self.closed = True
                    return None


async def recover_steer_receipts(inputs: RunInputs, row: dict, accessor: CheckpointStateAccessor, config: dict) -> dict:
    """Use committed root channels only. A pending write is not a checkpoint receipt."""
    state = row["run_inputs"]
    groups = {}
    for item in state["items"]:
        if item["mode"] == "steer" and item["status"] == "applying":
            invocation = state.get("steer_invocations", {}).get(item["id"])
            groups.setdefault(invocation, []).append(item["id"])

    outcomes = {}
    for invocation, keys in groups.items():
        try:
            # Pin the selected root checkpoint before materializing. A live head
            # read can include pending writes and a later Run may now own the head.
            selector = {GRAPH_INVOCATION_KEY: invocation} if invocation else None
            matches = [c async for c in accessor.checkpointer.alist(config, filter=selector, limit=1)]
            if not matches:
                continue
            saved = matches[0]
            checkpoint_id = saved.checkpoint["id"]
            snapshot = await accessor.aget({**config, "configurable": {**config["configurable"], "checkpoint_id": checkpoint_id}})
            if snapshot.config["configurable"].get("checkpoint_id") != checkpoint_id or (invocation and snapshot.metadata.get(GRAPH_INVOCATION_KEY) != invocation):
                continue
            values = snapshot.values
            ids = []
            if "applied_run_inputs" in values:
                progress = values["applied_run_inputs"]
                if not isinstance(progress.get("run_id"), str) or not isinstance(progress.get("ids"), list) or not all(isinstance(key, str) for key in progress["ids"]):
                    continue
                # Before the first delivery the channel can still belong to a previous Run.
                if progress["run_id"] == inputs.run_id:
                    ids = progress["ids"]
            elif "applied_run_inputs" in saved.checkpoint["channel_versions"]:
                # A version without its value can mean a missing checkpoint blob.
                continue
            for key in keys:
                if key in ids:
                    outcomes[key] = "applied"
                elif invocation:
                    # A legacy claim has no selector. The head cannot prove absence.
                    outcomes[key] = "not_applied"
        except Exception:
            logger.warning("Could not verify Steer inputs for Run %s", inputs.run_id, exc_info=True)
    return await inputs.recover_steers(row, outcomes) if outcomes else state


class RunInputControl:
    def __init__(self, inputs: RunInputs, *, agent_runs, thread_id: str, checkpointer, on_result=None, on_replan=None):
        self.inputs, self.agent_runs, self.thread_id, self.checkpointer = inputs, agent_runs, thread_id, checkpointer
        self.invocation_id: str | None = None
        self.delivered: set[str] = set()
        self.acknowledged: set[str] = set()
        self.delegations: list[dict] = []
        self.current_input: str | None = None
        self.steering_active = False
        self.tasks: set[asyncio.Task] = set()
        self.observed_tasks: set[asyncio.Task] = set()
        self.children: dict[ChildKey, tuple[ChildInputGate, str | None]] = {}
        self.interrupted_children: set[ChildKey] = set()
        self.receipts: list[HumanMessage] = []
        self.deferred_usage: list[tuple[str, dict[str, int], str | None, str | None]] = []
        self.pending_calls: set[ChildKey] = set()
        self.finished_calls: set[ChildKey] = set()
        self.on_result = on_result
        self.on_replan = on_replan
        self.abandoned = False

    def _find_child_key(self, call_id: str, *, only_open: bool = False) -> ChildKey | None:
        for key, (gate, _) in reversed(self.children.items()):
            if _child_call_id(key) == call_id and (not only_open or not gate.closed):
                return key
        return None

    def _reserve_child(self, key: ChildKey) -> ChildInputGate:
        if key in self.children and not self.children[key][0].closed:
            return self.children[key][0]
        # A provider can reuse a finished call's ID; no delivered steer holds the new work.
        self.interrupted_children.discard(key)
        gate = ChildInputGate(can_queue=not any(not old.resume.is_set() and not old.closed for old, _ in self.children.values()))
        self.children.pop(key, None)
        self.children[key] = (gate, None)
        return gate

    def child(self, call_id: str, dispatch_message_id: str | None = None) -> ChildInputGate:
        if dispatch_message_id:
            return self._reserve_child((dispatch_message_id, call_id))
        if call_id in self.children and not self.children[call_id][0].closed:
            return self.children[call_id][0]
        existing_key = self._find_child_key(call_id, only_open=True)
        if existing_key is not None:
            return self.children[existing_key][0]
        return self._reserve_child(call_id)

    def bind_execution(self, call_id: str, execution_id: str, dispatch_message_id: str | None = None):
        if dispatch_message_id:
            key: ChildKey = (dispatch_message_id, call_id)
        elif call_id in self.children and not self.children[call_id][0].closed:
            key = call_id
        else:
            key = self._find_child_key(call_id, only_open=True) or (call_id if call_id in self.children else None) or self._find_child_key(call_id) or call_id
        gate, _ = self.children[key]
        self.children[key] = (gate, execution_id)

    async def pending(self):
        state = await self.inputs.read()
        return [x for x in state["items"] if x["mode"] == "steer" and x["status"] in ("pending", "applying") and x["id"] not in self.delivered]

    async def deliver(self, state):
        from deerflow.agents.middlewares.token_usage_middleware import attribute_deferred_subagent_usage

        entries = await self.pending()
        if entries:
            entries = await self.inputs.claim_steer([x["id"] for x in entries], invocation_id=self.invocation_id)
        messages = [*attribute_deferred_subagent_usage(state.get("messages", []), self.deferred_usage), *self.receipts]
        self.receipts.clear()
        self.deferred_usage.clear()
        if entries:
            self.abandoned = False
            self.steering_active = True
            self.interrupted_children = set(self.children)
        # A resumed background child's wait_tool has already returned.
        # Delivery must pause it even if no tool saw the pending steer.
        for gate, _ in self.children.values():
            gate.resolve_steer(delivered=bool(entries))
        for entry in entries:
            self.delivered.add(entry["id"])
            direct = entry.get("source", "user") == "user"
            if direct:
                self.current_input = entry["id"]
            messages.append(
                HumanMessage(
                    content=entry["text"],
                    id=entry["message_id"],
                    name=None if direct else "extension-input",
                    additional_kwargs={"run_input_id": entry["id"], "run_input_source": entry.get("source", "user"), "run_id": self.inputs.run_id, **({"hide_from_ui": True, "untrusted_input": True} if not direct else {})},
                )
            )
        if not messages:
            return None
        update = {"messages": messages, "applied_run_inputs": {"run_id": self.inputs.run_id, "ids": sorted(self.delivered)}}
        if self.delegations:
            update["delegations"] = self.delegations[:]
            self.delegations.clear()
        return update

    async def confirm_checkpoint(self):
        # Confirm the graph's own durable write, including when summaries have
        # removed the original HumanMessage. Acceptance is never an ack.
        if self.checkpointer is None or self.delivered <= self.acknowledged:
            return
        value = await self.checkpointer.aget_tuple({"configurable": {"thread_id": self.thread_id, "checkpoint_ns": ""}})
        progress = value.checkpoint.get("channel_values", {}).get("applied_run_inputs", {}) if value else {}
        if progress.get("run_id") == self.inputs.run_id:
            ids = progress.get("ids", [])
            await self.inputs.acknowledge(ids)
            self.acknowledged.update(ids)

    async def wait_tool(self, request, handler):
        # Name the dispatching AIMessage, as the graph's own capture does, so
        # the steered entry and the captured one are the same delegation. Held
        # per wait, not per call id: a later response reusing the id while this
        # call is still observed must not take over its args or dispatch.
        call_id = request.tool_call["id"]
        message_id = find_tool_dispatch_message_id(getattr(request, "state", None), call_id)
        key = _child_key(call_id, message_id)
        dispatch = AIMessage(content="", id=message_id, tool_calls=[dict(request.tool_call)])
        self.finished_calls.discard(key)
        # Create the gate before scheduling: an immediately available input
        # can arrive before the tool handler reaches the native executor.
        gate = self._reserve_child(key)
        native = asyncio.create_task(handler(request))
        native.add_done_callback(lambda _: gate.close())
        self.tasks.add(native)
        try:
            while not native.done():
                pending = await self.pending()
                if pending:
                    for child_gate, _ in self.children.values():
                        child_gate.pause_for_pending_steer()
                # A sibling can pause this child just before withdrawal. Its
                # waiter must also return before the graph can reach deliver.
                if pending or gate.pending_steer:
                    self.pending_calls.add(key)
                    self.observed_tasks.add(native)
                    watcher = asyncio.create_task(self._observe(native, call_id, dispatch, result_id=gate.result_id))
                    self.tasks.add(watcher)
                    return ToolMessage(
                        id=gate.result_id,
                        content="The subagent result is pending and will arrive in this Run. The user has sent an updated requirement.",
                        tool_call_id=call_id,
                        name="task",
                        additional_kwargs={"subagent_pending": True, "run_id": self.inputs.run_id},
                    )
                await asyncio.wait([native], timeout=0.5)
            return await native
        except BaseException:
            native.cancel()
            await asyncio.gather(native, return_exceptions=True)
            raise

    async def _observe(self, native, call_id, dispatch, *, result_id: str | None = None):
        dispatch_id = dispatch.id if isinstance(dispatch.id, str) and dispatch.id else None
        key = _child_key(call_id, dispatch_id)
        try:
            result = await native
            message = result.update["messages"][0] if hasattr(result, "update") else result
        except asyncio.CancelledError:
            raise
        except Exception:
            message = self._failure(key, "failed", "The subagent result could not be collected")
        from deerflow.agents.middlewares.delegation_ledger import extract_delegations
        from deerflow.subagents.status_contract import SUBAGENT_TOKEN_USAGE_KEY, normalize_token_usage

        if result_id is None:
            child = self.children.get(key)
            if child is not None:
                result_id = child[0].result_id
            elif isinstance(message.id, str) and message.id:
                result_id = message.id
        self.finished_calls.add(key)
        self.delegations.extend({**entry, "run_id": self.inputs.run_id} for entry in extract_delegations([dispatch, message]))
        usage = normalize_token_usage(message.additional_kwargs.get(SUBAGENT_TOKEN_USAGE_KEY))
        if usage:
            self.deferred_usage.append((call_id, usage, dispatch_id, result_id))
        self.receipts.append(
            HumanMessage(
                content=json.dumps({"source": "subagent", "task_call_id": call_id, "result": message.content}, ensure_ascii=False),
                name=SUBAGENT_RESULT_MESSAGE_NAME,
                id=_receipt_message_id(self.inputs.run_id, dispatch_id, call_id),
                additional_kwargs={"hide_from_ui": True, "untrusted_input": True, "origin_task_id": call_id, "run_id": self.inputs.run_id},
            )
        )

    def _failure(self, key: ChildKey, status, text):
        from deerflow.subagents.status_contract import make_subagent_additional_kwargs

        call_id = _child_call_id(key)
        child = self.children.get(key)
        message = ToolMessage(id=child[0].result_id if child else None, content=text, tool_call_id=call_id, name="task", additional_kwargs=make_subagent_additional_kwargs(status, error=text))
        if self.on_result is not None:
            self.on_result(message)
        return message

    def resume_children(self, instructions=""):
        accepted = []
        for key, (gate, _) in self.children.items():
            if key in self.interrupted_children:
                if gate.release(instructions):
                    accepted.append(_child_call_id(key))
        return accepted

    async def stop_children(self, *, all_children=False):
        from deerflow.subagents.executor import get_background_task_result, request_cancel_background_task

        results = []
        for key, (gate, execution_id) in list(self.children.items()):
            if not all_children and key not in self.interrupted_children:
                continue
            if execution_id:
                result = get_background_task_result(execution_id)
                request_cancel_background_task(execution_id)
                if result is not None:
                    results.append(result)
            gate.release(stopping=True)
        for result in results:
            while not result.execution_done_event.is_set():
                await asyncio.sleep(0.05)

    async def finish_graph(self, state, runtime):
        await self.confirm_checkpoint()
        if runtime.context.get("stop_reason") in GOAL_RUN_HARD_STOP_REASONS:
            await self.stop_children(all_children=True)
            return None
        if self.steering_active:
            self.steering_active = False
            self.current_input = None
            if not self.abandoned:
                self.resume_children()
        while True:
            if await self.pending() or self.receipts:
                return {"jump_to": "model"}
            active = [x for x in self.tasks if not x.done()]
            if not active:
                # Input admission and this close serialize in the same store
                # transaction. A concurrent accepted steer must get a turn.
                if await self.inputs.close(self.delivered):
                    return None
                continue
            done, _ = await asyncio.wait(active, timeout=0.5, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task not in self.observed_tasks and not task.cancelled() and task.exception() is not None:
                    raise task.exception()

    async def close(self):
        from deerflow.subagents.executor import request_cancel_background_task

        for gate, execution_id in self.children.values():
            if execution_id:
                request_cancel_background_task(execution_id)
            gate.release(stopping=True)
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for key in self.pending_calls - self.finished_calls:
            self._failure(key, "cancelled", "The parent Run stopped before this subagent result was collected")
        self.on_result = None
        self.on_replan = None
        self.tasks.clear()
        self.observed_tasks.clear()
        self.children.clear()


def run_input_control(context) -> RunInputControl | None:
    from .inputs import INPUT_CONTEXT_KEY

    value = context.get(INPUT_CONTEXT_KEY) if isinstance(context, dict) else None
    return value if isinstance(value, RunInputControl) else None
