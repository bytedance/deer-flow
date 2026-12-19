"""Offline restart-and-resume benchmark and its evidence checks."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.benchmark.restart_resume import CALL, QUESTION, START, grade

pytestmark = pytest.mark.benchmark


def test_restart_and_resume_cli() -> None:
    result = subprocess.run([sys.executable, "-m", "scripts.benchmark.restart_resume"], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=150)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["passed"] and report["lookup_count"] == 1
    assert report["checks"] == {"pause": True, "restore": True, "continuation": True, "lookup": True, "answer": True, "cleanup": True, "runs": True}


def test_successful_run_and_right_answer_are_not_enough() -> None:
    history = [
        {"type": "human", "content": QUESTION},
        {"type": "ai", "tool_calls": [CALL]},
        {"type": "tool", "tool_call_id": CALL["id"], "status": "success", "content": START},
    ]
    answer = {"type": "ai", "content": START}
    saved = {"checkpoint_id": "a", "messages": history, "next": []}
    final = {"checkpoint_id": "b", "messages": [*history, answer], "next": []}
    pause = {"thread_id": "one", "after": saved, "runs": {"first": "success"}, "lookups": ["ceramics"], "cleanup": True}
    resume = {**pause, "before": saved, "after": final, "runs": {"first": "success", "second": "success"}}
    assert grade(pause, resume)["passed"]

    for change, failed in [
        ({"before": {**saved, "checkpoint_id": "other"}}, "restore"),
        ({"before": {**saved, "messages": history[:-1]}}, "restore"),
        ({"lookups": ["ceramics", "ceramics"]}, "lookup"),
        ({"after": {**final, "messages": [*history, history[0], answer]}}, "continuation"),
        ({"after": {**final, "next": ["model"]}}, "continuation"),
        ({"after": {**final, "messages": [*history, {**answer, "content": "09:00"}]}}, "answer"),
        ({"runs": {"first": "success", "second": "error"}}, "runs"),
        ({"cleanup": False}, "cleanup"),
    ]:
        report = grade(pause, resume | change)
        assert not report["passed"], change
        assert [name for name, passed in report["checks"].items() if not passed] == [failed], change

    assert not grade(pause | {"cleanup": False}, resume)["checks"]["cleanup"]
    wrong_call = [*history[:-1], {**history[-1], "tool_call_id": "unrelated"}]
    assert not grade({**pause, "after": {**saved, "messages": wrong_call}}, resume)["checks"]["pause"]
