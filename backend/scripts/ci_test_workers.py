"""Run one CI runner's share of the offline suite as parallel whole-file workers.

Usage: ci_test_workers.py RUNNER RUNNERS [make variable ...]

GitHub's standard Linux runners have four cores and one pytest process uses about
one. Each worker gets its own PostgreSQL database and Redis database, because the
suite assumes that no other process touches the ones it was given.

A few failed tests run once more after the workers are done. The runner is idle
then, as it was when each runner had one pytest process, so a test that only
fails under load becomes a warning and a broken test still fails the job.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

POSTGRES_VARIABLES = ("TEST_POSTGRES_URI", "DEDUPE_TEST_POSTGRES_URL", "DEERFLOW_TEST_WORKFLOW_POSTGRES")
# Finish inside the job timeout, so that a hung worker still prints its log.
TIMEOUT_SECONDS = 15 * 60
RETRY_TIMEOUT_SECONDS = 3 * 60
MAX_RETRIED_TESTS = 5


def worker_environment(worker: int) -> dict[str, str]:
    env = {**os.environ, "DEER_FLOW_TEST_REDIS_URL": f"redis://localhost:6379/{16 - worker}"}
    uri = os.environ.get("TEST_POSTGRES_URI")
    if uri:
        import psycopg

        name = f"{urlsplit(uri).path.lstrip('/')}_{worker}"
        with psycopg.connect(uri, autocommit=True) as connection:
            connection.execute(f'CREATE DATABASE "{name}"')
        own = urlunsplit(urlsplit(uri)._replace(path=f"/{name}"))
        env.update({variable: own for variable in POSTGRES_VARIABLES if variable in os.environ})
    return env


def failed_tests(log: str) -> list[str]:
    """Return the failed test IDs, or nothing if the worker failed in any other way."""
    # pytest exits with 1 only when tests failed; crashes and collection errors use other codes.
    if not re.search(r"^make.*\bError 1$", log, re.MULTILINE):
        return []
    tests = re.findall(r"^(?:FAILED|ERROR) (tests/.+?)(?: - .*)?$", log, re.MULTILINE)
    totals = [line for line in log.splitlines() if re.search(r"\bin \d[\d.]*s\b", line)]
    expected = sum(int(count) for count in re.findall(r"(\d+) (?:failed|errors?)\b", totals[-1])) if totals else 0
    return tests if len(tests) == expected else []


def pass_alone(tests: list[str], worker: int) -> bool:
    env = {**worker_environment(worker), "PYTHONPATH": ".", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    print("::group::Failed tests again, alone", flush=True)
    try:
        passed = subprocess.run(["uv", "run", "pytest", "-q", *tests], env=env, timeout=RETRY_TIMEOUT_SECONDS).returncode == 0
    except subprocess.TimeoutExpired:
        passed = False
    print("::endgroup::", flush=True)
    return passed


def main(runner: int, runners: int, *variables: str) -> int:
    workers = os.cpu_count() or 1
    running = {}
    with tempfile.TemporaryDirectory() as directory:
        for worker in range(1, workers + 1):
            group = (runner - 1) * workers + worker
            log = Path(directory) / f"{worker}.log"
            command = ["make", "test-shard", "TEST_SPLIT=files", f"SPLITS={runners * workers}", f"GROUP={group}", *variables]
            with log.open("wb") as output:
                process = subprocess.Popen(command, env=worker_environment(worker), stdout=output, stderr=subprocess.STDOUT)
            running[process] = (worker, log)

        started = time.monotonic()
        failed = []
        retry = []
        while running:
            for process in [process for process in running if process.poll() is not None]:
                worker, log = running.pop(process)
                text = log.read_text(encoding="utf-8", errors="replace")
                if process.returncode:
                    failed.append(worker)
                    retry.append(failed_tests(text))
                print(f"::group::Worker {worker} of {workers}: exit {process.returncode} after {time.monotonic() - started:.0f}s", flush=True)
                print(text)
                print("::endgroup::", flush=True)
            if running and time.monotonic() - started > TIMEOUT_SECONDS:
                for process, (worker, _) in running.items():
                    print(f"::error::Worker {worker} exceeded {TIMEOUT_SECONDS}s", flush=True)
                    process.kill()
                    process.wait()
            time.sleep(0.2)
    tests = sorted({test for tests in retry for test in tests})
    if failed and all(retry) and len(tests) <= MAX_RETRIED_TESTS and pass_alone(tests, workers + 1):
        for test in tests:
            print(f"::warning title=Flaky test::{test} failed next to other workers and passed alone.")
        return False
    if failed:
        print(f"::error::Failed workers: {sorted(failed)}. Search the log for 'FAILED' or 'ERROR'.")
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]), int(sys.argv[2]), *sys.argv[3:]))
