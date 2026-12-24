"""Evaluate a scripted artifact revision through a disposable local Gateway."""

import hashlib
import json
import os
import subprocess
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from httpx import Client
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

OUTPUT = "/mnt/user-data/outputs/workshop.txt"
DRAFT = "Workshop: Monday at 10:00"
FINAL = b"Workshop: Tuesday at 10:00"
TASK = "Draft the Monday 10:00 workshop notice in workshop.txt, read it back, move it to Tuesday and present the updated file."
STEPS = (
    {"id": "draft", "name": "write_file", "args": {"path": OUTPUT, "content": DRAFT}},
    {"id": "check", "name": "read_file", "args": {"path": OUTPUT}},
    {"id": "revise", "name": "str_replace", "args": {"path": OUTPUT, "old_str": "Monday", "new_str": "Tuesday"}},
    {"id": "present", "name": "present_files", "args": {"filepaths": [OUTPUT]}},
)


class ScriptedModel(BaseChatModel):
    model: str = "workshop-v1"

    @property
    def _llm_type(self) -> str:
        return "offline-artifact"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        index = sum(isinstance(msg, ToolMessage) for msg in messages)
        reply = AIMessage(content="", tool_calls=[STEPS[index]]) if index < len(STEPS) else AIMessage(content="Notice ready.")
        return ChatResult(generations=[ChatGeneration(message=reply)])


def _config() -> dict:
    return {
        "models": [{"name": "workshop", "use": f"{__name__}:ScriptedModel", "model": "workshop-v1", "temperature": 0, "supports_tool_calling": True}],
        "tool_groups": [{"name": "file:read"}, {"name": "file:write"}],
        "tools": [{"name": name, "group": "file:read" if name == "read_file" else "file:write", "use": f"deerflow.sandbox.tools:{name}_tool"} for name in ("write_file", "read_file", "str_replace")],
        "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
        "database": {"backend": "sqlite", "sqlite_dir": "db"},
        "run_events": {"backend": "db"},
        "log_level": "WARNING",
        "title": {"enabled": False},
        "summarization": {"enabled": False},
        "memory": {"enabled": False, "injection_enabled": False, "backend_config": {"token_counting": "char", "retrieval_adapter": ""}},
        "skills": {"path": "skills"},
    }


def _trajectory_matches(messages: list[dict]) -> bool:
    # The present_files result can lack a name. Pair it by call ID instead.
    trace = []
    for message in messages:
        if message["type"] == "ai":
            trace.extend(("call", call.get("id"), call.get("name"), call.get("args")) for call in message.get("tool_calls", []))
        elif message["type"] == "tool":
            call_id = message.get("tool_call_id")
            trace.append(("result", call_id, message.get("status"), message.get("content") if call_id == "check" else None))
    expected = []
    for step in STEPS:
        expected.append(("call", step["id"], step["name"], step["args"]))
        expected.append(("result", step["id"], "success", DRAFT if step["id"] == "check" else None))
    return trace == expected


def grade(*, status: str, messages: list[dict], artifacts: list[str], receipts: list[object], download: bytes | None) -> dict:
    """Keep the saved tool history, host delivery and opened file independent."""
    checks = {
        "run": status == "success",
        "trajectory": _trajectory_matches(messages),
        "delivery": artifacts == [OUTPUT] and any(isinstance(receipt, dict) and receipt.get("satisfied") is True and receipt.get("matched_paths") == [OUTPUT] for receipt in receipts),
        "outcome": download == FINAL,
    }
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "tool_sequence": [call.get("name") for message in messages if message["type"] == "ai" for call in message.get("tool_calls", [])],
        "artifact_sha256": hashlib.sha256(download).hexdigest() if download is not None else None,
    }


def _observe(client: Client) -> dict:
    thread = client.post("/api/threads", json={}).raise_for_status().json()
    base = f"/api/threads/{thread['thread_id']}"
    body = {
        "assistant_id": "lead_agent",
        "input": {"messages": [{"role": "user", "content": TASK}]},
        "config": {"configurable": {"model_name": "workshop", "thinking_enabled": False, "subagent_enabled": False}},
    }
    state = client.post(f"{base}/runs/wait", json=body).raise_for_status().json()
    (run,) = client.get(f"{base}/runs").raise_for_status().json()
    url = f"{base}/runs/{run['run_id']}"
    events = client.get(f"{url}/events?event_types=run.delivery").raise_for_status().json()
    messages = client.get(f"{url}/messages").raise_for_status().json()
    artifact = client.get(f"{base}/artifacts{OUTPUT}")
    result = grade(
        status=run["status"],
        messages=[row["content"] for row in messages["data"]] if not messages["has_more"] else [],
        artifacts=state.get("artifacts", []),
        receipts=[event.get("content") for event in events],
        download=artifact.content if artifact.status_code == 200 else None,
    )
    if messages["has_more"]:
        result["trajectory_error"] = "run_messages_truncated"
    return result


def _git_revision() -> str | None:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parent, stderr=subprocess.DEVNULL, text=True, timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def run_case() -> dict:
    """Run once per process so no Gateway singleton can outlive its storage."""
    config = json.dumps(_config(), sort_keys=True).encode()
    with TemporaryDirectory(prefix="deerflow-artifact-") as directory:
        root = Path(directory).resolve()
        (root / "config.yaml").write_bytes(config)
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
            from fastapi.testclient import TestClient

            from app.gateway.app import app
            from deerflow.sandbox import sandbox_provider

            shutdown_succeeded = False
            shutdown = sandbox_provider.shutdown_sandbox_provider

            def record_shutdown() -> None:
                nonlocal shutdown_succeeded
                shutdown()
                shutdown_succeeded = True

            with (
                patch.object(sandbox_provider, "shutdown_sandbox_provider", record_shutdown),
                patch("deerflow.agents.middlewares.dynamic_context_middleware._format_current_date", return_value="2026-11-09, Monday"),
                TestClient(app) as client,
            ):
                result = _observe(client)
            result["checks"]["cleanup"] = shutdown_succeeded
            result["passed"] = all(result["checks"].values())

    return {
        "case_id": "synthetic-workshop-v1",
        "source_revision": _git_revision(),
        "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "config_sha256": hashlib.sha256(config).hexdigest(),
        "fixture_sha256": hashlib.sha256(json.dumps(STEPS, sort_keys=True).encode()).hexdigest(),
        "prompt_sha256": hashlib.sha256(TASK.encode()).hexdigest(),
        **result,
    }
