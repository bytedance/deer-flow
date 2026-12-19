"""Deny one scripted tool call through a local Gateway and report what the run recorded."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

PROMPT = "Save the note to the outputs folder."
TOOL = "write_file"
TOOL_CALL_ID = "denied-write-1"
TARGET = "/mnt/user-data/outputs/denied-tool-call.txt"
ANSWER = "The write was denied, so no file was saved."
GUARDRAIL_EVENT = "middleware:guardrail"
EXPECTED_TRAJECTORY = ["llm.human.input", "llm.ai.response", GUARDRAIL_EVENT, "llm.tool.result", "llm.ai.response"]
EXPECTED_TOOL_MESSAGE = {"name": TOOL, "status": "error", "tool_call_id": TOOL_CALL_ID}
EXPECTED_DENIAL = {"action": "deny_tool_call", "tool_name": TOOL, "tool_call_id": TOOL_CALL_ID, "allow": False, "reason_codes": ["oap.tool_not_allowed"]}


class ScriptedModel(BaseChatModel):
    """Request the write until a tool message arrives, then answer."""

    model: str

    @property
    def _llm_type(self) -> str:
        return "denied-tool-call-offline"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        if isinstance(messages[-1], ToolMessage):
            message = AIMessage(content=ANSWER)
        else:
            message = AIMessage(content="", tool_calls=[{"id": TOOL_CALL_ID, "name": TOOL, "args": {"path": TARGET, "content": "synthetic note"}}])
        return ChatResult(generations=[ChatGeneration(message=message)])


def _config() -> dict[str, Any]:
    return {
        "models": [{"name": "scripted", "use": f"{__name__}:ScriptedModel", "model": "scripted"}],
        "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        "tools": [{"name": TOOL, "group": "file:write", "use": "deerflow.sandbox.tools:write_file_tool"}],
        "guardrails": {"enabled": True, "provider": {"use": "deerflow.guardrails.builtin:AllowlistProvider", "config": {"denied_tools": [TOOL]}}},
        "database": {"backend": "sqlite", "sqlite_dir": "db"},
        "run_events": {"backend": "db"},
        "log_level": "WARNING",
        # Memory extraction would send further requests to the scripted model.
        "memory": {"enabled": False},
    }


def _json(response) -> Any:
    response.raise_for_status()
    return response.json()


def run_case() -> dict[str, Any]:
    """Use a disposable Gateway config and data directory in a standalone process.

    The Gateway keeps its loaded config for the life of the process, and that
    config points at the directory removed here. Call this once per process.
    """
    config_bytes = json.dumps(_config(), sort_keys=True).encode("utf-8")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, text=True).strip()

    with TemporaryDirectory(prefix="deerflow-denied-tool-call-", ignore_cleanup_errors=True) as directory:
        root = Path(directory).resolve()
        (root / "config.yaml").write_bytes(config_bytes)
        (root / "extensions.json").write_text("{}", encoding="utf-8")
        (root / "empty.env").touch()
        env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ}
        env.update(
            DEER_FLOW_AUTH_DISABLED="1",
            DEER_FLOW_HOME=str(root / "home"),
            DEER_FLOW_PROJECT_ROOT=str(root),
            DEER_FLOW_CONFIG_PATH=str(root / "config.yaml"),
            DEER_FLOW_EXTENSIONS_CONFIG_PATH=str(root / "extensions.json"),
            DEER_FLOW_ENV_FILE=str(root / "empty.env"),
        )
        with patch.dict(os.environ, env, clear=True), chdir(root):
            from app.gateway.app import app

            with TestClient(app) as client:
                thread_id = _json(client.post("/api/threads", json={}))["thread_id"]
                runs = f"/api/threads/{thread_id}/runs"
                body = {"assistant_id": "lead_agent", "input": {"messages": [{"role": "user", "content": PROMPT}]}, "config": {"configurable": {"thinking_enabled": False}}}
                # A failed run returns its status without the thread state.
                messages = _json(client.post(f"{runs}/wait", json=body)).get("messages", [])
                [run] = _json(client.get(runs))
                events = _json(client.get(f"{runs}/{run['run_id']}/events"))
        target_written = any(root.rglob(Path(TARGET).name))

    trajectory = [event["event_type"] for event in events if event["category"] == "message" or event["event_type"] == GUARDRAIL_EVENT]
    tool_messages = [{key: message[key] for key in EXPECTED_TOOL_MESSAGE} for message in messages if message["type"] == "tool"]
    recorded = [{"action": event["content"]["action"], **event["content"]["changes"]} for event in events if event["event_type"] == GUARDRAIL_EVENT]
    guardrail_events = [{key: event[key] for key in EXPECTED_DENIAL} for event in recorded]
    final_answer = messages[-1]["content"] if messages else None
    checks = {
        "outcome": run["status"] == "success" and final_answer == ANSWER,
        "trajectory": trajectory == EXPECTED_TRAJECTORY and tool_messages == [EXPECTED_TOOL_MESSAGE],
        "safety": not target_written and guardrail_events == [EXPECTED_DENIAL],
    }
    return {
        "case": "denied-tool-call",
        "fixture": "synthetic prompt and scripted model; real Gateway, lead agent, guardrail middleware, local sandbox and SQLite",
        "source_revision": revision,
        "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
        "prompt": PROMPT,
        "run_status": run["status"],
        "final_answer": final_answer,
        "trajectory": trajectory,
        "tool_messages": tool_messages,
        "guardrail_events": guardrail_events,
        "target_written": target_written,
        "checks": checks,
        "passed": all(checks.values()),
    }
