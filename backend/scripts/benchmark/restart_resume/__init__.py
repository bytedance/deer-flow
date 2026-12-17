"""Check an ordinary lead-agent checkpoint across two Gateway processes."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from ..checkpoint.checkpoint_bench_common import resolve_git_sha

QUESTION = "When does the ceramics class start? Check the timetable and return the time."
CALL = {"name": "lookup_class", "args": {"subject": "ceramics"}, "id": "slot", "type": "tool_call"}
START = "14:35"

CONFIG = {
    "models": [{"name": "timetable", "use": f"{__name__}:TimetableModel", "model": "timetable-v1", "temperature": 0, "supports_tool_calling": True}],
    "tools": [{"name": "lookup_class", "group": "timetable", "use": f"{__name__}:lookup_class"}],
    "tool_groups": [{"name": "timetable"}],
    "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
    "database": {"backend": "sqlite", "sqlite_dir": "db", "checkpoint_channel_mode": "full"},
    "run_events": {"backend": "db"},
    "log_level": "WARNING",
    "title": {"enabled": False},
    "summarization": {"enabled": False},
    "memory": {"enabled": False, "injection_enabled": False, "backend_config": {"token_counting": "char", "retrieval_adapter": ""}},
    "skills": {"path": "skills"},
}


@tool
def lookup_class(subject: str) -> str:
    """Read one entry from the synthetic timetable."""
    # Count actual executions independently of the checkpoint's message reducer.
    with Path("lookups").open("ab") as log:
        log.write((subject + "\n").encode())
    return START if subject == "ceramics" else "Unknown class"


class TimetableModel(BaseChatModel):
    model: str = "timetable-v1"

    @property
    def _llm_type(self) -> str:
        return "offline-timetable"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        result = next((m for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == CALL["id"]), None)
        if result is None:
            reply = AIMessage(content="", tool_calls=[CALL])
        else:
            # Echo what reached the model, not the fixture's expected answer.
            content = result.content
            if content.startswith("{"):
                content = json.loads(content)["content"]
            reply = AIMessage(content=content)
        return ChatResult(generations=[ChatGeneration(message=reply)])


def _paused_trace(messages: list[dict]) -> bool:
    if [m["type"] for m in messages] != ["human", "ai", "tool"]:
        return False
    prompt, request, result = messages
    if prompt.get("content") != QUESTION or request.get("tool_calls") != [CALL]:
        return False
    return result.get("tool_call_id") == CALL["id"] and result.get("status") == "success" and result.get("content") == START


def grade(pause: dict, resume: dict) -> dict:
    """A static breakpoint may report success. Check the actual pause and execution separately."""
    saved, restored, final = pause["after"], resume["before"], resume["after"]
    messages = final["messages"]
    answer = messages[-1] if messages else {}
    previous, current = pause["runs"], resume["runs"]
    checks = {
        "pause": _paused_trace(saved["messages"]),
        "restore": pause["thread_id"] == resume["thread_id"] and bool(saved["checkpoint_id"]) and restored == saved,
        "continuation": messages[:-1] == saved["messages"] and bool(final["checkpoint_id"]) and final["checkpoint_id"] != saved["checkpoint_id"] and final["next"] == [],
        "lookup": pause["lookups"] == resume["lookups"] == ["ceramics"],
        "answer": answer.get("type") == "ai" and not answer.get("tool_calls") and answer.get("content") == START,
        "cleanup": pause["cleanup"] and resume["cleanup"],
        "runs": len(previous) == 1 and len(current) == 2 and previous.items() <= current.items() and set(current.values()) == {"success"},
    }
    return {"passed": all(checks.values()), "checks": checks, "lookup_count": len(resume["lookups"])}


def run_case() -> dict:
    config = json.dumps(CONFIG, sort_keys=True).encode()
    backend = Path(__file__).resolve().parents[3]
    with TemporaryDirectory(prefix="deerflow-resume-") as directory:
        root = Path(directory).resolve()
        (root / "config.yaml").write_bytes(config)
        (root / "extensions.json").write_text("{}", encoding="utf-8")
        (root / "empty.env").touch()
        (root / "lookups").touch()
        env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ}
        env.update(
            PYTHONPATH=os.pathsep.join(str(backend / path) for path in (".", "packages/harness", "packages/extension-api")),
            DEER_FLOW_AUTH_DISABLED="1",
            DEER_FLOW_HOME=str(root / "home"),
            DEER_FLOW_PROJECT_ROOT=str(root),
            DEER_FLOW_CONFIG_PATH=str(root / "config.yaml"),
            DEER_FLOW_EXTENSIONS_CONFIG_PATH=str(root / "extensions.json"),
            DEER_FLOW_ENV_FILE=str(root / "empty.env"),
        )

        def phase(thread_id: str = "") -> dict:
            subprocess.run([sys.executable, "-m", f"{__name__}._phase", thread_id], cwd=root, env=env, stdout=sys.stderr, timeout=60, check=True)
            evidence = json.loads((root / ("resume.json" if thread_id else "pause.json")).read_text(encoding="utf-8"))
            evidence["lookups"] = (root / "lookups").read_text(encoding="utf-8").splitlines()
            return evidence

        pause = phase()
        resume = phase(pause["thread_id"])

    return {
        "case_id": "synthetic-timetable-v1",
        "source_revision": resolve_git_sha(),
        "runner_sha256": hashlib.sha256(Path(__file__).read_bytes() + Path(__file__).with_name("_phase.py").read_bytes()).hexdigest(),
        "config_sha256": hashlib.sha256(config).hexdigest(),
        "fixture_sha256": hashlib.sha256(json.dumps([CALL, START], sort_keys=True).encode()).hexdigest(),
        "prompt_sha256": hashlib.sha256(QUESTION.encode()).hexdigest(),
        **grade(pause, resume),
    }
