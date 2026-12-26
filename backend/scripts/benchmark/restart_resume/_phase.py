"""One Gateway lifetime, started by the offline restart benchmark."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.gateway.app import app
from deerflow.sandbox import sandbox_provider

from . import QUESTION


def _read_state(client: TestClient, base: str) -> dict:
    response = client.get(f"{base}/state")
    if response.status_code == 404:
        return {"checkpoint_id": None, "next": [], "messages": []}
    state = response.raise_for_status().json()
    # Ignore system reminders, timestamps and other unrelated runtime metadata.
    fields = {"id", "type", "content", "tool_calls", "tool_call_id", "status"}
    messages = [{k: v for k, v in message.items() if k in fields} for message in state["values"]["messages"] if message["type"] != "system"]
    return {"checkpoint_id": state["checkpoint_id"], "next": state["next"], "messages": messages}


def observe(thread_id: str) -> None:
    # The Gateway logs and swallows provider errors on shutdown.
    cleanup = False
    shutdown = sandbox_provider.shutdown_sandbox_provider

    def record_shutdown() -> None:
        nonlocal cleanup
        shutdown()
        cleanup = True

    with (
        patch.object(sandbox_provider, "shutdown_sandbox_provider", record_shutdown),
        patch("deerflow.agents.middlewares.dynamic_context_middleware._format_current_date", return_value="2026-11-09, Monday"),
        TestClient(app) as client,
    ):
        body = {"assistant_id": "lead_agent", "config": {"configurable": {"model_name": "timetable", "thinking_enabled": False, "subagent_enabled": False}}}
        resuming = bool(thread_id)
        if not resuming:
            thread_id = client.post("/api/threads", json={}).raise_for_status().json()["thread_id"]
        base = f"/api/threads/{thread_id}"
        before = _read_state(client, base) if resuming else None
        if resuming:
            body["input"] = None
        else:
            body.update(input={"messages": [{"role": "user", "content": QUESTION}]}, interrupt_after=["tools"])

        if before is not None and not before["checkpoint_id"]:
            # Missing checkpoint: fail the case rather than starting another turn.
            state, runs = before, []
        else:
            client.post(f"{base}/runs/wait", json=body).raise_for_status()
            state = _read_state(client, base)
            runs = client.get(f"{base}/runs").raise_for_status().json()

    evidence = {"thread_id": thread_id, "before": before, "after": state, "runs": {run["run_id"]: run["status"] for run in runs}, "cleanup": cleanup}
    Path("resume.json" if resuming else "pause.json").write_text(json.dumps(evidence), encoding="utf-8")


if __name__ == "__main__":
    observe(sys.argv[1])
