"""Keep the benchmark script CI wired to the marker and Makefile targets."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS_DIR = REPO_ROOT / "backend/tests"
WORKFLOW = REPO_ROOT / ".github/workflows/backend-benchmark-tests.yml"
MARKER = "benchmark"

REQUIRED_PATHS = [
    "backend/scripts/benchmark/**",
    "backend/docs/AGENT_TASKS.md",
    "backend/tests/conftest.py",
    "backend/tests/fixtures/agent_tasks/**",
    "backend/tests/support/**",
    "backend/tests/test_bench_*.py",
    "backend/tests/test_benchmark_ci.py",
    "backend/pyproject.toml",
    "backend/uv.lock",
    "backend/Makefile",
    ".github/workflows/backend-benchmark-tests.yml",
]


def _workflow() -> dict:
    # BaseLoader preserves GitHub Actions' `on` key rather than YAML 1.1 bool True.
    return yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_every_bench_test_module_carries_the_benchmark_marker(ci_marked_modules: dict[str, set[str]]) -> None:
    bench_modules = {path.relative_to(TESTS_DIR).as_posix() for path in TESTS_DIR.glob("test_bench_*.py")}
    marked = ci_marked_modules[MARKER]

    assert bench_modules, "no test_bench_*.py modules found"
    assert marked == bench_modules


@pytest.mark.parametrize("event", ["push", "pull_request"])
def test_each_event_triggers_on_benchmark_scripts_and_tests(event: str) -> None:
    paths = _workflow()["on"][event]["paths"]

    for path in REQUIRED_PATHS:
        assert path in paths, f"{path} is missing from the {event} paths filter"


@pytest.mark.parametrize("event", ["push", "pull_request"])
def test_the_filter_does_not_cover_all_of_the_backend(event: str) -> None:
    paths = _workflow()["on"][event]["paths"]

    assert "backend/tests/**" not in paths
    assert "backend/app/**" not in paths
    assert "backend/packages/**" not in paths


def test_the_workflow_supersedes_in_flight_runs() -> None:
    concurrency = _workflow()["concurrency"]

    assert concurrency["group"].startswith("backend-benchmark-tests-")
    assert "${{ github.event.pull_request.number || github.ref }}" in concurrency["group"]
    assert concurrency["cancel-in-progress"] == "true"


def test_the_job_runs_the_benchmark_target_in_the_backend() -> None:
    steps = _workflow()["jobs"]["backend-benchmark-tests"]["steps"]
    step = next((item for item in steps if item.get("run") == "make test-benchmark"), None)

    assert step is not None, "the workflow must run make test-benchmark"
    assert step["working-directory"] == "backend"


def test_agent_task_job_uses_the_tested_checkout_and_publishes_only_a_summary():
    workflow = _workflow()
    assert "workflow_dispatch" in workflow["on"]
    for event in ("push", "pull_request"):
        paths = workflow["on"][event]["paths"]
        assert "backend/packages/harness/deerflow/agents/middlewares/summarization_middleware.py" in paths
    job = workflow["jobs"]["agent-task-smoke"]
    checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] == "false"
    smoke = next(step for step in job["steps"] if "support.agent_tasks_ci" in step.get("run", ""))
    assert smoke["working-directory"] == "backend" and '--expected-head "$GITHUB_SHA"' in smoke["run"]
    # Redirecting stdout creates a file before the archive writer starts.
    assert '--archive "$root/archive"' in smoke["run"] and '> "$root/summary.json"' in smoke["run"]
    assert "GITHUB_STEP_SUMMARY" in smoke["run"]
    assert not any("upload-artifact" in step.get("uses", "") or "--live" in step.get("run", "") for step in job["steps"])


def test_core_and_benchmark_selections_stay_complementary(ci_pytest_markers: dict[str, str]) -> None:
    assert ci_pytest_markers["test-shard"] == "not live and not bundled_extension and not benchmark"
    assert ci_pytest_markers["test-benchmark"] == "benchmark and not live"


def test_marker_is_registered() -> None:
    project = tomllib.loads((REPO_ROOT / "backend/pyproject.toml").read_text(encoding="utf-8"))
    markers = project["tool"]["pytest"]["ini_options"]["markers"]

    assert any(marker.startswith(f"{MARKER}:") for marker in markers), f"{MARKER} must be a registered pytest marker"
