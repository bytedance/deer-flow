"""Run one CI runner's share of the offline suite as parallel whole-file workers.

Usage: ci_test_workers.py RUNNER RUNNERS [make variable ...]

GitHub's standard Linux runners have four cores and one pytest process uses about
one. Each worker gets its own PostgreSQL database and Redis database, because the
suite assumes that no other process touches the ones it was given.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

POSTGRES_VARIABLES = ("TEST_POSTGRES_URI", "DEDUPE_TEST_POSTGRES_URL", "DEERFLOW_TEST_WORKFLOW_POSTGRES")
# Finish inside the job timeout, so that a hung worker still prints its log.
TIMEOUT_SECONDS = 15 * 60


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
        while running:
            for process in [process for process in running if process.poll() is not None]:
                worker, log = running.pop(process)
                if process.returncode:
                    failed.append(worker)
                print(f"::group::Worker {worker} of {workers}: exit {process.returncode} after {time.monotonic() - started:.0f}s", flush=True)
                print(log.read_text(encoding="utf-8", errors="replace"))
                print("::endgroup::", flush=True)
            if running and time.monotonic() - started > TIMEOUT_SECONDS:
                for process, (worker, _) in running.items():
                    print(f"::error::Worker {worker} exceeded {TIMEOUT_SECONDS}s", flush=True)
                    process.kill()
                    process.wait()
            time.sleep(0.2)
    if failed:
        print(f"::error::Failed workers: {sorted(failed)}. Search the log for 'FAILED' or 'ERROR'.")
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main(int(sys.argv[1]), int(sys.argv[2]), *sys.argv[3:]))
