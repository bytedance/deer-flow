"""End-to-end checks for the advisory Grimp suggestions-route pilot."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci_test_impact_report.py"
ROUTE = "backend/app/gateway/routers/suggestions.py"


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def checkout(tmp_path):
    pytest.importorskip("grimp")
    files = {
        "backend/app/__init__.py": "",
        "backend/app/gateway/__init__.py": "",
        "backend/app/gateway/routers/__init__.py": "",
        ROUTE: "def suggest(): return 1\n",
        "backend/app/gateway/app.py": "from app.gateway.routers import suggestions\n",
        "backend/packages/harness/deerflow/__init__.py": "",
        "backend/packages/extension-api/deerflow_extension_api/__init__.py": "",
        "backend/tests/test_direct.py": "from app.gateway.routers import suggestions\n",
        "backend/tests/test_transitive.py": "from app.gateway.app import create_app\n",
        "backend/tests/test_dynamic.py": 'target = "app.gateway.routers.suggestions:suggest"\n',
        "backend/tests/support/helpers.py": "from app.gateway.routers.suggestions import suggest\n",
        "backend/tests/test_helper.py": "from support.helpers import result\n",
        "backend/tests/test_unrelated.py": "import deerflow\n",
        "backend/.test_durations": json.dumps(
            {
                "tests/test_direct.py::test_a": 2,
                "tests/test_transitive.py::test_b": 3,
                "tests/test_dynamic.py::test_c": 1,
                "tests/test_helper.py::test_d": 4,
                "tests/test_unrelated.py::test_e": 10,
            }
        ),
    }
    for name, contents in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "-qm", "baseline")
    return tmp_path


def run_report(repo, changes):
    base = git(repo, "rev-parse", "HEAD")
    for name, content in changes.items():
        path = repo / name
        if content is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "-qm", "change")
    head = git(repo, "rev-parse", "HEAD")
    output = repo / "report.json"
    summary = repo / "summary.md"
    subprocess.run([sys.executable, str(SCRIPT), "--repo", str(repo), "--base-ref", base, "--pr-head-sha", head, "--output", str(output), "--summary", str(summary)], check=True, cwd=repo)
    data = json.loads(output.read_text())
    assert data["head_sha"] == head
    assert data["analysis_commit"] == head
    assert data["base_sha"] == base
    assert data["schema_version"] == 1
    assert data["analysis_seconds"] >= 0
    assert data["candidate_test_file_count"] == len(data["candidate_test_files"])
    assert data["report_only"] and not data["test_selection_enabled"]
    assert "Report only" in summary.read_text()
    return data


def test_reverse_imports_and_history_estimate(checkout):
    data = run_report(checkout, {ROUTE: "def suggest(): return 2\n"})
    assert data["status"] == "pilot_candidate"
    assert data["candidate_test_files"] == [
        "tests/test_direct.py",
        "tests/test_dynamic.py",
        "tests/test_helper.py",
        "tests/test_transitive.py",
    ]
    assert data["history"]["baseline_test_cases"] == 5
    assert data["history"]["candidate_test_cases"] == 4
    assert data["history"]["baseline_seconds"] == 20
    assert data["history"]["candidate_seconds"] == 10
    assert data["history"]["estimated_savings_seconds"] == 10
    assert "app.gateway.app" in data["impacted_modules"]
    assert "deerflow" not in data["impacted_modules"]


def test_mixed_unvalidated_path_is_fallback_but_keeps_candidates(checkout):
    data = run_report(checkout, {ROUTE: "def suggest(): return 2\n", "backend/config.yaml": "changed: true\n"})
    assert data["status"] == "full_suite_fallback"
    assert "unvalidated_changed_paths" in data["fallback_reasons"]
    assert "tests/test_direct.py" in data["candidate_test_files"]


def test_non_pilot_change_is_not_applicable(checkout):
    data = run_report(checkout, {"backend/config.yaml": "changed: true\n"})
    assert data["status"] == "not_applicable"
    assert data["candidate_test_files"] == []


def test_deleted_pilot_is_fallback(checkout):
    data = run_report(checkout, {ROUTE: None})
    assert data["status"] == "full_suite_fallback"
    assert "pilot_path_not_modified" in data["fallback_reasons"]


def test_conftest_impact_is_conservative(checkout):
    data = run_report(
        checkout,
        {
            ROUTE: "def suggest(): return 2\n",
            "backend/tests/conftest.py": "from app.gateway.routers import suggestions\n",
        },
    )
    assert data["status"] == "full_suite_fallback"
    assert "affected_conftest" in data["fallback_reasons"]
    assert "tests/test_unrelated.py" in data["candidate_test_files"]


def test_unknown_ast_is_fallback(checkout):
    data = run_report(checkout, {ROUTE: "def suggest(): return 2\n", "backend/tests/test_invalid.py": "def not_python("})
    assert data["status"] == "full_suite_fallback"
    assert "test_source_unreadable" in data["fallback_reasons"]


def test_report_workflow_is_read_only_and_independent():
    workflow = yaml.load((ROOT / ".github/workflows/backend-test-impact-report.yml").read_text(), Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"pull_request"}
    assert workflow["permissions"] == {"contents": "read"}
    assert ROUTE in workflow["on"]["pull_request"]["paths"]
    assert all("permissions" not in job for job in workflow["jobs"].values())
    unit = yaml.load((ROOT / ".github/workflows/backend-unit-tests.yml").read_text(), Loader=yaml.BaseLoader)
    assert unit["jobs"]["backend-unit-tests"]["strategy"]["matrix"]["shard"] == [str(i) for i in range(1, 9)]
    assert unit["jobs"]["backend-unit-tests"]["needs"] == "changes"


def unit_workflow():
    return yaml.load((ROOT / ".github/workflows/backend-unit-tests.yml").read_text(), Loader=yaml.BaseLoader)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (ROUTE, "true"),
        ("scripts/ci_test_impact_report.py", "true"),
        ("backend/tests/test_ci_test_impact_report.py", "true"),
        (".github/workflows/backend-test-impact-report.yml", "true"),
        ("backend/app/gateway/routers/threads.py", "false"),
        ("README.md", "false"),
    ],
)
def test_junit_evidence_follows_pilot_scope(checkout, path, expected):
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("bash required to exercise the GitHub Actions step")
    step = next(step for step in unit_workflow()["jobs"]["changes"]["steps"] if step.get("id") == "impact-pilot")
    assert step["if"] == "github.event_name == 'pull_request'"
    changed = checkout / path
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.write_text("changed\n", encoding="utf-8")
    git(checkout, "add", "-A")
    git(checkout, "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "-qm", "change")
    output = checkout / "github-output"
    subprocess.run([bash, "-e", "-c", step["run"]], cwd=checkout, env={**os.environ, "GITHUB_OUTPUT": str(output)}, check=True)
    assert output.read_text().strip() == f"junit={expected}"


def test_junit_wiring_preserves_shards_and_failure_outcome(tmp_path):
    jobs = unit_workflow()["jobs"]
    workflow = jobs["backend-unit-tests"]
    assert workflow["if"] == "needs.changes.outputs.backend == 'true' && needs.changes.outputs.docs_only != 'true'"
    assert jobs["changes"]["outputs"]["impact_pilot_junit"] == "${{ steps.impact-pilot.outputs.junit }}"
    assert workflow["strategy"]["matrix"]["shard"] == [str(i) for i in range(1, 9)]
    run = next(step for step in workflow["steps"] if step["name"].startswith("Run unit tests of backend"))
    assert run["run"] == "make test-shard SPLITS=${{ strategy.job-total }} GROUP=${{ matrix.shard }}"
    assert run["env"]["TEST_SPLIT"] == "${{ inputs.file_shards && 'files' || 'cases' }}"
    assert run["env"]["TEST_JUNIT_PATH"] == "${{ needs.changes.outputs.impact_pilot_junit == 'true' && format('{0}/backend-unit-junit.xml', runner.temp) || '' }}"
    assert "PYTEST_ADDOPTS" not in run["env"]
    upload = next(step for step in workflow["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert "always()" in upload["if"] and "!cancelled()" in upload["if"]
    assert "needs.changes.outputs.impact_pilot_junit == 'true'" in upload["if"]
    assert upload["continue-on-error"] == "true"
    assert upload["with"]["retention-days"] == "30"
    assert upload["with"]["if-no-files-found"] == "warn"
    for field in ["github.event.pull_request.head.sha", "github.sha", "matrix.shard", "github.run_attempt"]:
        assert field in upload["with"]["name"]
    assert upload["with"]["path"] == "${{ runner.temp }}/backend-unit-junit.xml"

    # Exercise pytest with the actual artifact options from the workflow. A
    # failure must remain a failure and the XML must carry an exact file path.
    make = shutil.which("make")
    if not make or os.name == "nt":
        pytest.skip("POSIX make required to exercise the shard command")
    report_path = tmp_path / "backend-unit-junit.xml"
    command = [make, "-n", "test-shard", "SPLITS=8", "GROUP=2"]
    ordinary = subprocess.check_output(command + ["TEST_JUNIT_PATH="], cwd=ROOT / "backend", text=True)
    pilot = subprocess.check_output(command + [f"TEST_JUNIT_PATH={report_path}"], cwd=ROOT / "backend", text=True)
    ordinary_args = shlex.split(next(line for line in ordinary.splitlines() if "uv run pytest" in line))
    pilot_args = shlex.split(next(line for line in pilot.splitlines() if "uv run pytest" in line))
    assert not any(arg.startswith("--junitxml") for arg in ordinary_args)
    start = pilot_args.index(f"--junitxml={report_path}")
    options = pilot_args[start : start + 7]
    assert pilot_args[:start] + pilot_args[start + 7 :] == ordinary_args
    # Pass the evidence options directly; PYTEST_ADDOPTS would also modify
    # any nested pytest invocations.
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_example.py").write_text(
        "def test_pass():\n    print('passing output')\n    assert True\ndef test_fail():\n    print('failing output')\n    assert False\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--noconftest", "-c", os.devnull, "--rootdir", ".", *options, "tests"],
        cwd=tmp_path,
        env={key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    report = ET.parse(tmp_path / "backend-unit-junit.xml")
    cases = {case.attrib["name"]: case for case in report.iter("testcase")}
    assert set(cases) == {"test_pass", "test_fail"}
    assert all(case.attrib["file"] == "tests/test_example.py" for case in cases.values())
    assert cases["test_pass"].find("failure") is None
    assert cases["test_fail"].find("failure") is not None
    assert not list(report.iter("system-out")) and not list(report.iter("system-err"))
