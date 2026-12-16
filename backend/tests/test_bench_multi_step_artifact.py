"""Exercise the real Gateway once, then check the independent evidence gates."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.benchmark.multi_step_artifact import DRAFT, FINAL, OUTPUT, STEPS, _git_revision, grade

pytestmark = pytest.mark.benchmark


@pytest.mark.parametrize("error", [subprocess.CalledProcessError(128, "git"), FileNotFoundError(), subprocess.TimeoutExpired("git", 5)])
def test_git_revision_is_optional(error: Exception) -> None:
    with patch.object(subprocess, "check_output", side_effect=error):
        assert _git_revision() is None


@pytest.mark.parametrize("shutdown_failure", [False, True])
def test_offline_artifact_cli(tmp_path: Path, shutdown_failure: bool) -> None:
    # Start with fresh Gateway singletons, not pytest's shared application.
    backend = Path(__file__).resolve().parents[1]
    report = tmp_path / "report.json"
    module = "scripts.benchmark.multi_step_artifact"
    command = ["-m", module]
    if shutdown_failure:
        # Inject after real cleanup; Gateway logs the error and still exits normally.
        command = [
            "-c",
            f"""
from unittest.mock import patch
from deerflow.sandbox import sandbox_provider
from {module}.__main__ import main
shutdown = sandbox_provider.shutdown_sandbox_provider
def fail_after_shutdown():
    shutdown()
    raise RuntimeError("injected sandbox shutdown failure")
with patch.object(sandbox_provider, "shutdown_sandbox_provider", fail_after_shutdown):
    raise SystemExit(main())
""",
        ]
    result = subprocess.run(
        [sys.executable, *command, "--output", str(report)],
        cwd=backend,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(str(backend / path) for path in (".", "packages/harness", "packages/extension-api"))},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert report.is_file(), result.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["checks"] == {"run": True, "trajectory": True, "delivery": True, "outcome": True, "cleanup": not shutdown_failure}
    assert data["tool_sequence"] == ["write_file", "read_file", "str_replace", "present_files"]
    assert data["artifact_sha256"] == hashlib.sha256(b"Workshop: Tuesday at 10:00").hexdigest()
    assert data["passed"] is not shutdown_failure
    assert result.returncode == int(shutdown_failure)
    if shutdown_failure:
        assert "injected sandbox shutdown failure" in result.stderr


def test_grader_rejects_incomplete_or_conflicting_evidence() -> None:
    messages = []
    for step in STEPS:
        messages.append({"type": "ai", "tool_calls": [step]})
        messages.append({"type": "tool", "tool_call_id": step["id"], "status": "success", "content": DRAFT if step["id"] == "check" else "OK"})
    evidence = {"status": "success", "messages": messages, "artifacts": [OUTPUT], "receipts": [{"satisfied": True, "matched_paths": [OUTPUT]}], "download": FINAL}
    assert grade(**evidence)["passed"]

    draft, read, edit, present = (messages[i : i + 2] for i in range(0, len(messages), 2))
    for change, failed in [
        ({"status": "error"}, "run"),
        ({"download": DRAFT.encode()}, "outcome"),
        ({"download": None}, "outcome"),
        ({"artifacts": []}, "delivery"),
        ({"receipts": [{"satisfied": True, "matched_paths": ["other.txt"]}]}, "delivery"),
        ({"messages": [*messages[:-1], {**messages[-1], "tool_call_id": "revise"}]}, "trajectory"),
        ({"messages": messages[:-1]}, "trajectory"),
        ({"messages": draft + edit + read + present}, "trajectory"),
        ({"messages": [*draft, read[0], {**read[1], "content": "Unrelated notice"}, *edit, *present]}, "trajectory"),
        ({"messages": [*messages[:-1], {**messages[-1], "status": "error"}]}, "trajectory"),
    ]:
        result = grade(**(evidence | change))
        assert not result["passed"], change
        assert [name for name, passed in result["checks"].items() if not passed] == [failed], change
