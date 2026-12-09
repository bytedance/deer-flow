from __future__ import annotations

import os
import socket
import subprocess
import unittest
import uuid
from pathlib import Path

from fabric_test_safety.guard import SafetyViolation, TestRunBoundary, assert_safe_redis


class DeerFlowTestBoundaryContract(unittest.TestCase):
    def test_launcher_environment_is_marked_and_isolated(self) -> None:
        run_id = os.environ.get("LAF_TEST_RUN_ID")
        root = os.environ.get("LAF_TEST_ROOT")
        self.assertIsNotNone(run_id, "tests must use the isolated launcher")
        self.assertIsNotNone(root, "tests must use the isolated launcher")
        parsed = uuid.UUID(str(run_id))
        marker = Path(str(root)) / TestRunBoundary.MARKER_NAME
        self.assertTrue(marker.is_file())
        self.assertIn(parsed.hex, marker.read_text(encoding="utf-8"))

    def test_production_redis_is_rejected_locally(self) -> None:
        run_id = uuid.UUID(str(os.environ["LAF_TEST_RUN_ID"]))
        with self.assertRaises(SafetyViolation):
            assert_safe_redis(
                "redis://127.0.0.1:56380/0",
                run_id=run_id,
                namespace=f"test:{run_id.hex}:",
            )

    def test_runtime_guard_refuses_non_loopback_before_connect(self) -> None:
        connection = socket.socket()
        self.addCleanup(connection.close)
        with self.assertRaisesRegex(SafetyViolation, "non-loopback"):
            connection.connect(("10.255.255.1", 6379))

    def test_real_provider_home_cannot_be_read(self) -> None:
        protected = os.environ["LAF_DENY_CREDENTIAL_ROOTS"].split(os.pathsep)
        candidate = Path(protected[0]) / "auth.json"
        with self.assertRaisesRegex(SafetyViolation, "credential"):
            candidate.read_text(encoding="utf-8")

    def test_provider_cli_fixture_cannot_reach_real_cli(self) -> None:
        completed = subprocess.run(["codex"], check=False, capture_output=True, text=True)
        self.assertNotEqual(completed.returncode, 0)

    @unittest.skipUnless(os.environ.get("LAF_OS_SANDBOXED"), "requires root transient OS sandbox")
    def test_external_sandbox_effects_and_redis_marker(self) -> None:
        self.assertEqual(sorted(path.name for path in Path("/sys/class/net").iterdir()), ["lo"])
        self.assertFalse(Path("/home/founder/.codex").exists())
        mount_lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
        self.assertTrue(any(len(line.split()) > 4 and line.split()[4] == "/tmp" for line in mount_lines))

        production_probe = subprocess.run(
            ["/usr/bin/redis-cli", "-h", "127.0.0.1", "-p", "56380", "PING"],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
        self.assertNotEqual(production_probe.returncode, 0)

        redis_url = os.environ["LAF_TEST_REDIS_URL"]
        port = redis_url.rsplit(":", 1)[1].split("/", 1)[0]
        run_id = uuid.UUID(os.environ["LAF_TEST_RUN_ID"])
        marker = subprocess.run(
            [
                "/usr/bin/redis-cli",
                "-h",
                "127.0.0.1",
                "-p",
                port,
                "--raw",
                "GET",
                f"test:{run_id.hex}:__run_marker__",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
        self.assertEqual(marker.stdout.strip(), run_id.hex)

        cgroup_path = next(
            line.split("::", 1)[1]
            for line in Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines()
            if "::" in line
        )
        cgroup = Path("/sys/fs/cgroup") / cgroup_path.lstrip("/")
        self.assertNotEqual((cgroup / "memory.max").read_text(encoding="utf-8").strip(), "max")
        self.assertNotEqual((cgroup / "pids.max").read_text(encoding="utf-8").strip(), "max")
        quota, _period = (cgroup / "cpu.max").read_text(encoding="utf-8").split()
        self.assertNotEqual(quota, "max")


if __name__ == "__main__":
    unittest.main()
