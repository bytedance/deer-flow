"""Offline contract tests for the PR triage command."""

import json
import os
import select
import shlex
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
EXCLUDED_ENV = {
    name: "SENSITIVE-MARKER"
    for name in (
        "GH_TOKEN",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "CODEX_API_KEY",
    )
}


class TestPrTriageScript(TestCase):
    def test_entry_points(self):
        cases = (
            ("ok", "completed", 0),
            ("clean_env", "completed", 0),
            ("quota", "rate_limited", 1),
            ("quota_before_bad_request", "rate_limited", 1),
            ("quota_before_malformed_failure", "rate_limited", 1),
            ("failure", "failed", 1),
            ("echoed_snapshot", "failed", 1),
            ("invalid", "invalid_output", 1),
            ("extra_field", "invalid_output", 1),
            ("p1_without_evidence", "invalid_output", 1),
            ("p2_without_evidence", "invalid_output", 1),
            ("oversized_result", "invalid_output", 1),
            ("result_at_limit", "completed", 0),
            ("missing_output", "invalid_output", 1),
            ("timeout", "timeout", 1),
            ("missing_cli", "unavailable", 1),
            ("invalid_snapshot", "invalid_input", 2),
            ("oversized_snapshot", "invalid_input", 2),
        )
        for source, status, code in cases:
            with (
                self.subTest(source=source),
                tempfile.TemporaryDirectory() as directory,
            ):
                self._run_case(Path(directory), source, status, code)

    def test_rejects_nonpositive_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            run = self._invoke(Path(directory), timeout="0")
        self.assertEqual(run.returncode, 2)
        self.assertIn("--timeout must be positive", run.stderr)
        self.assertEqual(run.stdout, "")

    def test_rejects_non_utf8_snapshot_text_before_cli_lookup(self):
        invalid_text = b"\xff".decode("utf-8", errors="surrogateescape")
        for field in ("title", "diff"):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self._write_inputs(root, None, {**SNAPSHOT, field: invalid_text})
                run = self._invoke(root, timeout="5")
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertEqual(json.loads(run.stdout)["status"], "invalid_input")

    def test_resolves_launcher_and_codex_home_before_changing_directory(self):
        with tempfile.TemporaryDirectory(prefix="deerflow triage ") as directory:
            root = Path(directory)
            home = root / "user"
            home.mkdir()
            self._write_inputs(
                root,
                f"assert Path(os.environ['CODEX_HOME']).samefile({str(home)!r})\np.write_text({json.dumps(RESULT)!r}, encoding='utf-8')",
            )
            for codex_home in (str(home), "./user"):
                with self.subTest(codex_home=codex_home):
                    run = self._invoke(root, timeout="5", PATH=".", CODEX_HOME=codex_home)
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                    self.assertEqual(json.loads(run.stdout)["analysis"], RESULT)

    @skipUnless(os.name == "posix", "POSIX FIFO and process group required")
    def test_timeout_stops_launcher_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ready_path = root / "ready"
            release_path = root / "release"
            os.mkfifo(ready_path)
            os.mkfifo(release_path)
            worker = f"ready = open({str(ready_path)!r}, 'wb', buffering=0); ready.write(b'1'); open({str(release_path)!r}, 'rb', buffering=0).read(1)"
            self._write_inputs(root, f"subprocess.Popen([sys.executable, '-c', {worker!r}]).wait()")
            with (
                os.fdopen(os.open(ready_path, os.O_RDONLY | os.O_NONBLOCK), "rb", buffering=0) as ready,
                os.fdopen(os.open(release_path, os.O_RDWR), "wb", buffering=0) as release,
            ):
                try:
                    run = self._invoke(root, timeout="3")
                    self.assertEqual(run.returncode, 1, run.stderr)
                    self.assertEqual(json.loads(run.stdout)["status"], "timeout")
                    self.assertEqual(ready.read(1), b"1", "the launcher child never started")
                    self.assertTrue(
                        select.select([ready], [], [], 2)[0],
                        "the launcher child is still running",
                    )
                    self.assertEqual(ready.read(1), b"")
                finally:
                    release.write(b"1")

    def _run_case(self, tmp_path, source, status, code):
        snapshot = SNAPSHOT.copy()
        if source == "invalid_snapshot":
            snapshot["head_sha"] = "a"
        elif source == "oversized_snapshot":
            snapshot["diff"] = "x" * (128 * 1024)
        quota = {
            "type": "turn.failed",
            "error": {"message": "unexpected status 429 Too Many Requests"},
        }
        bad_request = {
            "type": "turn.failed",
            "error": {"message": "unexpected status 400: PR #429"},
        }
        malformed_failure = {"type": "turn.failed", "error": "unknown"}
        valid_result = f"p.write_text({json.dumps(RESULT)!r}, encoding='utf-8')"
        result_json = json.dumps(RESULT)
        cases = {
            "ok": valid_result,
            "clean_env": f"assert not ({set(EXCLUDED_ENV)!r} & os.environ.keys()); assert os.environ['CODEX_HOME']; {valid_result}",
            "quota": f"if '--json' not in sys.argv:\n    sys.exit(2)\nprint({json.dumps(quota)!r}); sys.exit(1)",
            "quota_before_bad_request": f"print({json.dumps(quota)!r}); print({json.dumps(bad_request)!r}); sys.exit(1)",
            "quota_before_malformed_failure": f"print({json.dumps(quota)!r}); print({json.dumps(malformed_failure)!r}); sys.exit(1)",
            "failure": "sys.stderr.write('provider failure SENSITIVE-MARKER'); sys.exit(7)",
            "echoed_snapshot": f"sys.stderr.write(prompt); print({json.dumps(bad_request)!r}); sys.exit(1)",
            "invalid": "p.write_text('{}', encoding='utf-8')",
            "extra_field": f"p.write_text({json.dumps({**RESULT, 'unexpected': True})!r}, encoding='utf-8')",
            "p1_without_evidence": f"p.write_text({json.dumps({**RESULT, 'priority': 'P1', 'evidence': []})!r}, encoding='utf-8')",
            "p2_without_evidence": f"p.write_text({json.dumps({**RESULT, 'priority': 'P2', 'evidence': []})!r}, encoding='utf-8')",
            "oversized_result": f"p.write_text({result_json!r}.ljust(128 * 1024 + 1), encoding='utf-8')",
            "result_at_limit": f"p.write_text({result_json!r}.ljust(128 * 1024), encoding='utf-8')",
            "timeout": "time.sleep(5)",
        }
        if source == "echoed_snapshot":
            snapshot["number"] = 429
        fake_body = None if source == "missing_cli" else cases.get(source, "pass")
        self._write_inputs(tmp_path, fake_body, snapshot)
        run = self._invoke(tmp_path, timeout="1" if source == "timeout" else "5")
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

    def _write_inputs(self, root, fake_body, snapshot=SNAPSHOT):
        (root / "snapshot.json").write_text(json.dumps(snapshot), encoding="utf-8")
        if fake_body is None:
            return
        fake = root / "fake_codex.py"
        fake.write_text(
            "import os, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "assert 'GH_TOKEN' not in os.environ\n"
            "assert '--ignore-user-config' in sys.argv\n"
            "assert sys.argv[sys.argv.index('--disable') + 1] == 'shell_tool'\n"
            "assert sys.argv[sys.argv.index('--sandbox') + 1] == 'read-only'\n"
            "prompt = sys.stdin.read()\n"
            "assert 'Clarify CLI help' in prompt\n"
            "p = Path(sys.argv[sys.argv.index('-o') + 1])\n" + fake_body + "\n",
            encoding="utf-8",
        )
        if os.name == "nt":
            (root / "codex.cmd").write_text(
                f'@echo off\n"{sys.executable}" "%~dp0{fake.name}" %*\n',
                encoding="mbcs",
            )
        else:
            launcher = root / "codex"
            launcher.write_text(
                f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fake))} "$@"\n',
                encoding="utf-8",
            )
            launcher.chmod(0o700)

    def _command(self, root, timeout):
        script = root / SCRIPT.name
        script.write_bytes(SCRIPT.read_bytes())
        return [
            sys.executable,
            str(script),
            str(root / "snapshot.json"),
            "--timeout",
            timeout,
        ]

    def _environment(self, root):
        return {
            **os.environ,
            **EXCLUDED_ENV,
            "PATH": str(root),
            "HOME": str(root),
            "CODEX_HOME": str(root / ".codex"),
        }

    def _invoke(self, root, timeout, **env):
        return subprocess.run(
            self._command(root, timeout),
            cwd=root,
            env={**self._environment(root), **env},
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
