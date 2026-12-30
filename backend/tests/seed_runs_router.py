"""Test-only run/message seeder for history replay (#3352, #9530).

Mounted **only** by ``scripts/run_replay_gateway.py`` (the replay e2e gateway)
and never by the production app, so it cannot ship. It lets a Playwright spec
stand up a thread whose per-run messages and subtask steps exercise the frontend's
reload / history-rebuild ordering path — with no real model, no recording, and
no API key.

Why a seeder instead of recording a conversation: issue #3352 only reproduces
when the checkpoint no longer holds the older messages (post-compression), so
the frontend rebuilds them from the per-run history endpoints. A seeder lets us
create exactly that precondition deterministically — runs in the run store +
per-run ``category="message"`` events, and **no checkpoint** — so on reload the
buggy ``findLatestUnloadedRunIndex`` + prepend in ``core/threads/hooks.ts`` is
the sole source of truth and its reversed order becomes observable.

It writes through the gateway's OWN ``app.state.run_store`` +
``app.state.run_event_store`` using the request's auth context, so the seeded
``user_id`` matches the browser session that reads it back. The event shape
mirrors exactly what ``runtime/journal.py`` writes for real runs
(``event_type`` ``llm.human.input`` / ``llm.ai.response``, ``category``
``"message"``, ``content`` = ``message.model_dump()``, ``metadata.caller`` =
``"lead_agent"``).
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel

router = APIRouter(prefix="/api/test-only", tags=["test-only"])

_EVENT_TYPE = {"human": "llm.human.input", "ai": "llm.ai.response", "tool": "llm.tool.result"}


class SeedMessage(BaseModel):
    role: Literal["human", "ai"]
    content: str
    id: str


class SeedTask(BaseModel):
    role: Literal["task"]
    id: str
    task_id: str
    description: str
    steps: list[str]


class SeedRun(BaseModel):
    run_id: str
    # ISO timestamp; RunManager.list_by_thread sorts newest-first by created_at,
    # so a later created_at must mean a later run for the ordering to be faithful.
    created_at: str
    messages: list[SeedMessage | SeedTask]


class SeedRunsBody(BaseModel):
    thread_id: str
    runs: list[SeedRun]


@router.post("/seed-runs")
async def seed_runs(body: SeedRunsBody, request: Request) -> dict:
    """Seed runs + per-run message events for the authenticated user.

    No checkpoint is written: that is the whole point — it forces the frontend's
    reload path to rebuild history from the per-run endpoints (the #3352 bug
    site) instead of the (correctly ordered) checkpoint snapshot.
    """
    from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

    from deerflow.subagents.step_events import subagent_run_event

    run_store = request.app.state.run_store
    event_store = request.app.state.run_event_store

    def message_event(msg: BaseMessage) -> dict:
        return {"event_type": _EVENT_TYPE[msg.type], "category": "message", "content": msg.model_dump(), "metadata": {"caller": "lead_agent"}}

    for run in body.runs:
        # user_id defaults (AUTO) to the request's auth context, matching the
        # browser session that will read these runs back via GET /runs.
        await run_store.put(
            run.run_id,
            thread_id=body.thread_id,
            assistant_id="lead_agent",
            status="success",
            created_at=run.created_at,
        )
        events = []
        for m in run.messages:
            if isinstance(m, SeedMessage):
                msg = (HumanMessage if m.role == "human" else AIMessage)(content=m.content, id=m.id)
                events.append(message_event(msg))
                continue

            call = {"name": "task", "id": m.task_id, "args": {"description": m.description}}
            events.append(message_event(AIMessage(id=m.id, content="", tool_calls=[call])))
            for index, name in enumerate(m.steps, 1):
                # Use the worker's event conversion so a lost dispatch ID breaks replay.
                step = subagent_run_event(
                    {
                        "type": "task_running",
                        "dispatch_message_id": m.id,
                        "task_id": m.task_id,
                        "message_index": index,
                        "message": {"type": "tool", "name": name, "content": "ok"},
                    }
                )
                assert step is not None
                events.append(step)
            result = ToolMessage(id=f"{m.id}-result", name="task", tool_call_id=m.task_id, content="Done", additional_kwargs={"subagent_status": "completed"})
            events.append(message_event(result))
        # One batch per run so seq is monotonic and run1's messages precede
        # run2's; the gateway reads them back per-run anyway.
        await event_store.put_batch([dict(event, thread_id=body.thread_id, run_id=run.run_id, created_at=run.created_at) for event in events])

    return {"ok": True, "thread_id": body.thread_id, "runs": len(body.runs)}
