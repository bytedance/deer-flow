"""Exercise the real child-process pipe, without running Claude or an API."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[2] / "skills/public/skill-creator"


def _load_evaluator(skill_root):
    spec = importlib.util.spec_from_file_location("skill_creator_run_eval", skill_root / "scripts/run_eval.py")
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


@pytest.fixture
def evaluator(monkeypatch):
    monkeypatch.syspath_prepend(str(SKILL_ROOT))
    return _load_evaluator(SKILL_ROOT)


@pytest.mark.skipif(os.name == "nt", reason="The evaluator currently uses POSIX select on subprocess pipes")
@pytest.mark.parametrize("event_kind", ["assistant", "stream"])
@pytest.mark.parametrize("newline", [True, False])
@pytest.mark.parametrize("matches", [True, False])
def test_drains_completed_child_output(evaluator, monkeypatch, tmp_path, event_kind, newline, matches):
    real_popen = subprocess.Popen
    children = []

    def completed_child(cmd, **kwargs):
        command = next((tmp_path / ".claude/commands").glob("*.md")).stem
        target = command if matches else "another-skill"
        if event_kind == "assistant":
            events = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Skill", "input": {"skill": target}}]}}]
        else:
            events = [
                {"type": "stream_event", "event": {"type": "content_block_start", "content_block": {"type": "tool_use", "name": "Read"}}},
                {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": json.dumps({"file_path": target + ".md"})}}},
                {"type": "stream_event", "event": {"type": "content_block_stop"}},
            ]
        payload = "not-json\n" + "\n".join(json.dumps(event) for event in events) + ("\n" if newline else "")
        child = real_popen([sys.executable, "-c", "import sys; sys.stdout.write(sys.argv[1])", payload], **kwargs)
        children.append(child)
        # Force the real-world race deterministically: process exit precedes poll.
        child.wait(timeout=5)
        return child

    monkeypatch.setattr(evaluator.subprocess, "Popen", completed_child)
    assert evaluator.run_single_query("query", "example", "description", 5, str(tmp_path)) is matches
    assert not list((tmp_path / ".claude/commands").glob("*.md"))
    for child in children:
        child.stdout.close()


def test_missing_claude_cli_fails_eval(monkeypatch, tmp_path):
    # Use the real importable module (not the fixture's synthetic one) so the
    # worker function stays picklable for the ProcessPoolExecutor.
    monkeypatch.syspath_prepend(str(SKILL_ROOT))
    import scripts.run_eval as evaluator

    def missing_claude(cmd, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", "claude")

    monkeypatch.setattr(evaluator.subprocess, "Popen", missing_claude)
    # The monkeypatch above only applies in this process. Spawned workers
    # (macOS/Windows) import the module fresh and look `claude` up on PATH,
    # so also point PATH at an empty directory: every worker then takes the
    # missing-executable branch deterministically instead of launching a
    # developer's configured Claude CLI (or passing with an inert fake).
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    eval_set = [{"query": "What is two plus two?", "should_trigger": False}]
    with pytest.raises(evaluator.EvalLaunchError):
        evaluator.run_eval(eval_set, "example", "description", 1, 5, tmp_path, runs_per_query=1)
    assert not list((tmp_path / ".claude/commands").glob("*.md"))


@pytest.mark.skipif(os.name == "nt", reason="The evaluator currently uses POSIX select on subprocess pipes")
def test_mid_run_io_error_is_not_a_launch_failure(evaluator, monkeypatch, tmp_path):
    real_popen = subprocess.Popen

    def failing_read(fd, n):
        raise OSError(28, "No space left on device")

    def completed_child(cmd, **kwargs):
        child = real_popen([sys.executable, "-c", "import sys; sys.stdout.write('x')"], **kwargs)
        child.wait(timeout=5)
        # Arm the failure only after spawn: Popen itself reads its error
        # pipe with os.read, and that read must stay a launch-path read.
        monkeypatch.setattr(evaluator.os, "read", failing_read)
        return child

    monkeypatch.setattr(evaluator.subprocess, "Popen", completed_child)
    # A mid-run IO error must not be reclassified as a launch failure:
    # run_eval scores it as a failed query instead of aborting the eval.
    with pytest.raises(OSError) as excinfo:
        evaluator.run_single_query("query", "example", "description", 5, str(tmp_path))
    assert not isinstance(excinfo.value, evaluator.EvalLaunchError)


def test_run_loop_main_reports_launch_failure_cleanly(monkeypatch, tmp_path, capsys):
    monkeypatch.syspath_prepend(str(SKILL_ROOT))
    import scripts.run_loop as loop

    skill_dir = tmp_path / "skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("---\nname: example\ndescription: test skill\n---\n\nBody.\n", encoding="utf-8")
    eval_set = tmp_path / "eval.json"
    eval_set.write_text(json.dumps([{"query": "q", "should_trigger": False}]), encoding="utf-8")

    def launch_failure(**kwargs):
        raise loop.EvalLaunchError("Failed to start the evaluator worker: missing")

    monkeypatch.setattr(loop, "run_loop", launch_failure)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_loop", "--eval-set", str(eval_set), "--skill-path", str(skill_dir), "--model", "test", "--report", "none"],
    )
    with pytest.raises(SystemExit) as excinfo:
        loop.main()
    assert excinfo.value.code == 1
    assert "Error: Failed to start the evaluator worker: missing" in capsys.readouterr().err


def test_evaluator_import_preserves_bytecode_setting(monkeypatch, tmp_path):
    isolated = tmp_path / "skill"
    shutil.copytree(SKILL_ROOT, isolated, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    monkeypatch.syspath_prepend(str(isolated))
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.delitem(sys.modules, "scripts.utils", raising=False)
    monkeypatch.delitem(sys.modules, "scripts", raising=False)
    _load_evaluator(isolated)
    assert not list(isolated.rglob("*.pyc"))
    assert sys.dont_write_bytecode is False


@pytest.mark.parametrize("second_label", [True, False])
def test_optimizer_rejects_duplicate_queries_before_evaluation(tmp_path, second_label):
    eval_set = tmp_path / "eval.json"
    rows = [{"query": "Summarize this PDF", "should_trigger": label} for label in (True, second_label)]
    eval_set.write_text(json.dumps(rows), encoding="utf-8")
    args = ["--skill-path", str(SKILL_ROOT), "--eval-set", str(eval_set), "--model", "offline-test", "--report", "none", "--max-iterations", "1"]
    result = subprocess.run(
        [sys.executable, "-B", "-m", "scripts.run_loop", *args],
        cwd=tmp_path,
        env={**os.environ, "PATH": "", "PYTHONPATH": str(SKILL_ROOT)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert "duplicate query" in result.stderr
    assert "use --runs-per-query" in result.stderr
    assert not result.stdout
