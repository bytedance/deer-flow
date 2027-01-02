"""Exercise the real child-process pipe, without running Claude or an API."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[2] / "skills/public/skill-creator"


def _load_evaluator(skill_root, rel_path="scripts/run_eval.py", module_name="skill_creator_run_eval"):
    spec = importlib.util.spec_from_file_location(module_name, skill_root / rel_path)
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


class _ScriptExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] | None = None
        self.scripts: list[str] = []
        self.script_end_tags = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "script":
            self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._chunks is not None:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.script_end_tags += 1
            if self._chunks is not None:
                self.scripts.append("".join(self._chunks))
                self._chunks = None


@pytest.mark.parametrize(
    "content",
    ["<script>alert(1)</script>", "<!-- comment -->", "a & b > c", r"\u0026 and \u003c", "line1\u2028line2\u2029"],
    ids=["closing-script-tag", "html-comment", "html-entities", "literal-unicode-escape", "unicode-line-separators"],
)
def test_eval_viewer_escapes_embedded_json_for_script_context(tmp_path, content):
    out = tmp_path / "eval-1" / "with_skill" / "outputs" / "page.html"
    out.parent.mkdir(parents=True)
    out.write_text(content, encoding="utf-8")
    viewer = _load_evaluator(SKILL_ROOT, "eval-viewer/generate_review.py", "skill_creator_generate_review")
    parser = _ScriptExtractor()
    parser.feed(viewer.generate_html(viewer.find_runs(tmp_path), "demo"))
    parser.close()
    inline_scripts = [script for script in parser.scripts if script.strip()]
    assert len(inline_scripts) == 1
    payload_tail = inline_scripts[0].split("const EMBEDDED_DATA = ", 1)[1]
    embedded, end = json.JSONDecoder().raw_decode(payload_tail)
    assert parser.script_end_tags == 2
    assert not any(ch in payload_tail[:end] for ch in ("<", ">", "&", "\u2028", "\u2029"))
    assert embedded["runs"][0]["outputs"][0]["content"] == content
