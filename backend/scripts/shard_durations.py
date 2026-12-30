"""Collect the offline test manifest, check for drift and combine CI timing samples."""

from __future__ import annotations

import heapq
import json
import math
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from statistics import median

BASELINE = Path(".test_durations")
SAMPLES = range(1, 4)


def pytest_addoption(parser):
    parser.addoption("--shard-manifest", nargs=2, metavar=("FILE", "SPLITS"))


def pytest_collection_finish(session):
    """Record the exact expected partition from one independent, unsharded collection."""
    from pytest_split.algorithms import Algorithms

    path, splits = session.config.getoption("--shard-manifest")
    ids = {item.nodeid for item in session.items}
    if not ids or len(ids) != len(session.items):
        raise ValueError("Expected a nonempty collection with unique test IDs")
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    groups = Algorithms.least_duration.value(int(splits), session.items, baseline)
    manifest = [[item.nodeid for item in group.selected] for group in groups]
    if {nodeid for group in manifest for nodeid in group} != ids:
        raise ValueError("Shard assignments do not cover the collected test IDs")
    Path(path).write_text(json.dumps(manifest), encoding="utf-8")


def step_ratio(jobs: list[dict]) -> float | None:
    """Compare only the test steps of complete, successful matrices of any size."""
    times = {}
    expected = set()
    for job in jobs:
        for step in job["steps"]:
            name = step["name"]
            match = re.fullmatch(r"Run unit tests of backend \(shard (\d+) of (\d+)\)", name)
            if not match:
                continue
            expected.add(int(match[2]))
            name = int(match[1])
            if name in times or step["conclusion"] != "success" or job["conclusion"] != "success":
                return None
            seconds = (datetime.fromisoformat(step["completed_at"]) - datetime.fromisoformat(step["started_at"])).total_seconds()
            if seconds <= 0:
                return None
            times[name] = seconds
    if len(expected) != 1 or times.keys() != set(range(1, expected.pop() + 1)):
        return None
    return max(times.values()) / min(times.values())


def recent_ratios() -> list[float | None]:
    def api(path):
        return json.loads(subprocess.check_output(["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}"]))

    runs = api("workflows/backend-unit-tests.yml/runs?branch=main&event=push&status=success&per_page=3")
    return [step_ratio(api(f"runs/{run['id']}/jobs?per_page=100")["jobs"]) for run in runs["workflow_runs"]]


def refresh_reason(missing: int, total: int, baseline_size: int, additions: list[int], ratios: list[float | None]) -> str:
    if missing / total > 0.05:
        return "More than 5% of cases have no timing."
    # Renaming a few tests must not reset the clock on the rest of the file.
    if max(additions, default=0) < baseline_size / 2:
        return "No refresh of at least half the baseline in the past 30 days."
    if len(ratios) == 3 and all(ratio is not None and ratio > 1.2 for ratio in ratios):
        return "The slowest test step exceeded the fastest by over 20% in three consecutive successful main runs."
    return ""


def check(manifest: list[list[str]], ids: set[str]) -> None:
    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    missing = len(ids - baseline.keys())
    reason = "Manual refresh."
    if os.environ["GITHUB_EVENT_NAME"] == "schedule":
        log = subprocess.check_output(["git", "log", "--since=30 days ago", "--format=", "--numstat", "--", str(BASELINE)], text=True)
        additions = [int(line.split()[0]) for line in log.splitlines() if line.strip()]
        reason = refresh_reason(missing, len(ids), len(baseline), additions, [])
        if not reason:
            ratios = recent_ratios()
            print("Recent slowest/fastest test step ratios:", ratios)
            reason = refresh_reason(missing, len(ids), len(baseline), additions, ratios)

    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        print(f"{missing:,} of {len(ids):,} tests lack timings. {reason or 'No refresh needed.'}", file=summary)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"shards={json.dumps(list(range(1, len(manifest) + 1)))}", file=output)
        print(f"refresh={str(bool(reason)).lower()}", file=output)


def unique_timings(pairs):
    timings = dict(pairs)
    if len(timings) != len(pairs):
        raise ValueError("Duplicate test ID in timing sample")
    return timings


def combine(manifest: list[list[str]], directory: Path) -> dict[str, float]:
    result = {}
    for shard, group in enumerate(manifest, 1):
        samples = []
        for sample in SAMPLES:
            path = directory / f"sample-{sample}-{shard}.json"
            timings = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_timings)
            if not isinstance(timings, dict) or timings.keys() != set(group):
                raise ValueError(f"{path} does not match the expected shard")
            for seconds in timings.values():
                if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
                    raise ValueError(f"Invalid timing in {path}")
            samples.append(timings)
        for nodeid in group:
            result[nodeid] = median(sample[nodeid] for sample in samples)
    return result


def projected_loads(durations: dict[str, float], splits: int) -> list[float]:
    # Equal-duration ties cannot affect the sorted loads of least_duration.
    loads = [0.0] * splits
    for seconds in sorted(durations.values(), reverse=True):
        heapq.heapreplace(loads, loads[0] + seconds)
    return sorted(loads)


def main(command: str, directory: Path) -> None:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    ids = {nodeid for group in manifest for nodeid in group}
    if not manifest or not all(manifest) or len(ids) != sum(map(len, manifest)):
        raise ValueError("Empty shard or duplicate test ID in manifest")
    if command == "check":
        check(manifest, ids)
    elif command == "combine":
        result = combine(manifest, directory)
        old = [sum(result[nodeid] for nodeid in group) for group in manifest]
        new = projected_loads(result, len(manifest))
        print(f"Validated {len(result):,} cases in each of three {len(manifest)}-shard runs.")
        print(f"Estimated per-shard test time using the measured medians changes from {min(old):.1f}–{max(old):.1f}s to {min(new):.1f}–{max(new):.1f}s. This excludes collection and job setup.")
        (directory / "durations.json").write_text(json.dumps(result, sort_keys=True, indent=4) + "\n", encoding="utf-8")
    else:
        raise ValueError(f"Unknown command {command!r}")


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
