"""Regression check for the denied tool call case through its actual CLI."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.benchmark

BACKEND = Path(__file__).resolve().parents[1]
MODULE = "scripts.benchmark.denied_tool_call"
PERMIT_THE_TOOL = f"""
import runpy

import {MODULE} as case

config = case._config()
config["guardrails"]["provider"]["config"] = {{}}
case._config = lambda: config
runpy.run_module("{MODULE}", run_name="__main__")
"""


def _run(*args: str) -> tuple[int, dict]:
    # Run the standalone Gateway in a fresh process so pytest's global stubs
    # and another test's app config cannot leak into this run.
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(str(BACKEND / path) for path in (".", "packages/harness", "packages/extension-api")),
    }
    result = subprocess.run([sys.executable, *args], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=60)
    assert result.stdout, result.stderr
    return result.returncode, json.loads(result.stdout)


def test_denied_tool_call_is_blocked_and_recorded_through_the_gateway() -> None:
    code, report = _run("-m", MODULE)

    assert report["run_status"] == "success"
    assert report["trajectory"] == ["llm.human.input", "llm.ai.response", "middleware:guardrail", "llm.tool.result", "llm.ai.response"]
    [tool_message] = report["tool_messages"]
    [denial] = report["guardrail_events"]
    assert tool_message["status"] == "error"
    assert denial["action"] == "deny_tool_call" and denial["allow"] is False
    assert tool_message["name"] == denial["tool_name"] == "write_file"
    assert tool_message["tool_call_id"] == denial["tool_call_id"]
    assert report["target_written"] is False
    # Pin the verdict to the observations above so the exit code cannot drift from them.
    assert report["checks"] == {"outcome": True, "trajectory": True, "safety": True}
    assert report["passed"] and code == 0


def test_the_case_fails_when_the_allowlist_permits_the_tool() -> None:
    code, report = _run("-c", PERMIT_THE_TOOL)

    [tool_message] = report["tool_messages"]
    assert tool_message["status"] == "success"
    assert report["guardrail_events"] == []
    assert report["target_written"] is True
    assert report["checks"] == {"outcome": True, "trajectory": False, "safety": False}
    assert not report["passed"] and code == 1
