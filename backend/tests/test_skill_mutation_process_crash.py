"""Real SIGKILL verifies journal/file ordering, not exception-only simulation."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from test_skill_mutations import CONTENT, NEW, host, stage  # noqa: F401 -- shared real-SQLite fixture


@pytest.fixture(scope="module")
def crash_worker(tmp_path_factory):
    errors = tmp_path_factory.mktemp("crash-worker") / "stderr.txt"
    program = Path(__file__).parent / "fixtures" / "skill_mutation_crash_worker.py"
    with errors.open("wb") as stderr, subprocess.Popen([sys.executable, str(program)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, text=True, start_new_session=True) as worker:

        def run(args):
            # Ends the worker and its forked child, so a hang fails this test instead of blocking it.
            watchdog = threading.Timer(30, os.killpg, (worker.pid, signal.SIGKILL))
            watchdog.start()
            try:
                worker.stdin.write(json.dumps(args) + "\n")
                worker.stdin.flush()
                return worker.stdout.readline().strip(), errors.read_text(encoding="utf-8")
            finally:
                watchdog.cancel()

        yield run


@pytest.mark.skipif(os.name != "posix", reason="P0 publication supports POSIX only")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary,expected",
    [
        ("prepared", "ABORTED"),
        ("written", "ABORTED"),
        ("file_synced", "ABORTED"),
        ("renamed", "APPLIED"),
        ("directory_synced", "APPLIED"),
        ("response_lost", "APPLIED"),
    ],
)
async def test_sigkill_recovers_without_replay_or_double_version(host, crash_worker, boundary, expected):  # noqa: F811 -- injected fixture
    proposal = await stage(host)
    await host.service.check(proposal_id=proposal.proposal_id)
    args = {
        "base": str(host.storage._paths.base_dir),
        "skills": str(host.storage.get_skills_root_path()),
        "database": str(host.sessions.kw["bind"].url),
        "grant": host.binding.access.model_dump(mode="json"),
        "proposal": proposal.proposal_id,
        "boundary": boundary,
    }
    exit_code, stderr = await asyncio.to_thread(crash_worker, args)
    assert exit_code == str(-signal.SIGKILL), stderr
    await asyncio.to_thread(host.recovery.recover_owner, "owner")
    operation = await host.service.find_operation(idempotency_key="crash-commit")
    assert operation.publication == expected
    expected_content = NEW if expected == "APPLIED" else CONTENT
    assert host.storage.get_custom_skill_file("example").read_text(encoding="utf-8") == expected_content
    first_revision = host.runtime.read_revision(host.storage, "example")
    await asyncio.to_thread(host.recovery.recover_owner, "owner")
    assert host.runtime.read_revision(host.storage, "example") == first_revision
    assert first_revision == (operation.after_revision if expected == "APPLIED" else operation.before_revision)
    assert not list(host.storage.get_custom_skill_dir("example").parent.glob(".host-mutation-*"))
