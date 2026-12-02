"""Offline contract tests for the PR triage command."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, skipUnless

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pr_triage.py"
SHA = "a" * 40
SNAPSHOT = {
    "repository": "bytedance/deer-flow",
    "number": 42,
    "head_sha": SHA,
    "title": "Clarify CLI help",
    "diff": "- Old help\n+ New help",
}
RESULT = {
    "priority": "unclassified",
    "summary": "Help text only.",
    "evidence": ["The old help line changed."],
    "next_step": "Confirm the documented command.",
}


@skipUnless(os.name == "posix", "POSIX fake CLI executable required")
class TestPrTriageScript(TestCase):
    def test_entry_points(self):
        cases = (
            ("ok", "completed", 0),
            ("quota", "rate_limited", 1),
            ("failure", "failed", 1),
            ("invalid", "invalid_output", 1),
            ("missing_output", "invalid_output", 1),
            ("timeout", "timeout", 1),
            ("missing_cli", "unavailable", 1),
            ("invalid_snapshot", "invalid_input", 2),
            ("oversized_snapshot", "invalid_input", 2),
        )
        for source, status, code in cases:
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                self._run_case(Path(directory), source, status, code)

    def _run_case(self, tmp_path, source, status, code):
        fake = tmp_path / "codex"
        snapshot_path = tmp_path / "snapshot.json"
        snapshot = SNAPSHOT.copy()
        if source == "invalid_snapshot":
            snapshot["head_sha"] = "a"
        elif source == "oversized_snapshot":
            snapshot["diff"] = "x" * (128 * 1024)
        snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")
        cases = {
            "ok": f"p.write_text({json.dumps(RESULT)!r}, encoding='utf-8')",
            "quota": "sys.stderr.write('429 rate limit SENSITIVE-MARKER'); sys.exit(1)",
            "failure": "sys.stderr.write('provider failure SENSITIVE-MARKER'); sys.exit(7)",
            "invalid": "p.write_text('{}', encoding='utf-8')",
            "timeout": "time.sleep(5)",
        }
        if source not in {"missing_cli", "invalid_snapshot", "oversized_snapshot"}:
            fake.write_text(
                f"#!{sys.executable}\n"
                "import os, sys, time\n"
                "from pathlib import Path\n"
                "assert 'GH_TOKEN' not in os.environ\n"
                "assert '--ignore-user-config' in sys.argv\n"
            "assert sys.argv[sys.argv.index('--disable') + 1] == 'shell_tool'\n"
                "assert sys.argv[sys.argv.index('--sandbox') + 1] == 'read-only'\n"
                "assert 'Clarify CLI help' in sys.stdin.read()\n"
                "p = Path(sys.argv[sys.argv.index('-o') + 1])\n"
                + cases.get(source, "pass") + "\n",
                encoding="utf-8",
            )
            fake.chmod(0o700)
        cli_timeout = "1" if source == "timeout" else "5"
        run = subprocess.run(
            [sys.executable, str(SCRIPT), str(snapshot_path), "--timeout", cli_timeout],
            env={**os.environ, "PATH": str(tmp_path), "GH_TOKEN": "SENSITIVE-MARKER"},
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        self.assertEqual(run.returncode, code, run.stdout + run.stderr)
        payload = json.loads(run.stdout)
        self.assertEqual(payload["status"], status)
        self.assertNotIn("SENSITIVE-MARKER", run.stdout + run.stderr)
        if code == 0:
            self.assertEqual(payload.get("analysis"), RESULT)
        else:
            self.assertNotIn("analysis", payload)
        if status != "invalid_input":
            self.assertEqual(payload["head_sha"], SHA)
