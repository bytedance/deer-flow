"""Opt-in whole-file scheduling for the backend's offline pytest shards."""

from __future__ import annotations

import json
import math
from pathlib import Path
from statistics import median

import pytest

_IGNORED = pytest.StashKey[set[Path]]()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--file-shard", nargs=2, type=int, metavar=("GROUP", "SPLITS"), help="Collect only the files assigned to this 1-based shard.")


def _file_weights(config: pytest.Config) -> dict[str, float]:
    # Discover from the checkout, including new files with no timing history.
    tests = config.rootpath / "tests"
    patterns = config.getini("python_files")
    weights = {}
    for path in tests.rglob("*.py"):
        if path.is_relative_to(tests / "blocking_io") or not any(path.match(pattern) for pattern in patterns):
            continue
        weights[path.relative_to(config.rootpath).as_posix()] = 0.0

    try:
        durations = json.loads(Path(config.getoption("--durations-path")).read_text(encoding="utf-8"))
        if not isinstance(durations, dict):
            raise ValueError("expected a mapping from node IDs to seconds")
        for nodeid, seconds in durations.items():
            name = nodeid.partition("::")[0]
            if name in weights:
                if not math.isfinite(seconds) or seconds < 0:
                    raise ValueError(f"invalid duration for {nodeid}")
                weights[name] += seconds
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        raise pytest.UsageError(f"Cannot read test durations: {exc}") from exc

    fallback = median([weight for weight in weights.values() if weight] or [1.0])
    return {name: weight or fallback for name, weight in weights.items()}


def pytest_configure(config: pytest.Config) -> None:
    shard = config.getoption("--file-shard")
    if shard is None:
        return
    if config.getoption("--splits") is not None or config.getoption("--store-durations"):
        raise pytest.UsageError("File shards cannot be split again or used to refresh durations")
    group, splits = shard
    if not 1 <= group <= splits:
        raise pytest.UsageError("--file-shard requires 1 <= GROUP <= SPLITS")

    weights = _file_weights(config)
    if splits > len(weights):
        raise pytest.UsageError("More file shards than test files")

    # Largest files first. Stable ties keep independent workers in agreement.
    loads = [0.0] * splits
    ignored = set()
    for name in sorted(weights, key=lambda name: (-weights[name], name)):
        worker = min(range(splits), key=loads.__getitem__)
        loads[worker] += weights[name]
        if worker + 1 != group:
            ignored.add(config.rootpath / name)
    config.stash[_IGNORED] = ignored


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    # Defer to pytest's own discovery rules for everything else.
    ignored = config.stash.get(_IGNORED, None)
    if ignored and collection_path in ignored:
        return True
    return None
