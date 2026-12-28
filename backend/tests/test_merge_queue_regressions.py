"""Report-only merge queue regression pilot contracts."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/merge_queue_regressions.py"
MANIFEST = ROOT / ".github/merge-queue-regressions.json"
WORKFLOW = ROOT / ".github/workflows/merge-queue-regressions.yml"


def invoke(*args: str):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, cwd=ROOT)


def test_manifest_uses_initial_regression_sample():
    manifest = json.loads(MANIFEST.read_text())
    assert len(manifest["backend"]["selectors"]) == 11
    assert manifest["backend"]["baseline_cases"] == 85
    assert len(manifest["frontend"]["selectors"]) == manifest["frontend"]["baseline_cases"] == 2
    assert len({item["selector"] for item in manifest["backend"]["selectors"]}) == 11
    assert all(item["fix_prs"] for suite in ("backend", "frontend") for item in manifest[suite]["selectors"])


@pytest.mark.parametrize(
    "paths,expected",
    [
        (["README.md"], False),
        (["docs/guide/test.md"], False),
        (["README.md", "frontend/src/core/settings/store.ts"], True),
        (["backend/packages/harness/deerflow/models/factory.py"], True),
        (["new/unknown.py"], True),
        ([], True),
        (None, True),
    ],
)
def test_frontend_scope_is_conservative(paths, expected):
    result = invoke("scope", "--paths-json", json.dumps(paths))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["frontend"] is expected


def test_scope_plan_defaults_to_both_when_base_unavailable(tmp_path):
    report = tmp_path / "plan.json"
    result = invoke("plan", "--event", "merge_group", "--base-sha", "0" * 40, "--report", str(report))
    assert result.returncode == 0, result.stderr
    data = json.loads(report.read_text())
    assert data["frontend"] is True
    assert data["reason"] == "unknown-diff"
    assert data["candidate_sha"] == subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()


@pytest.mark.parametrize(
    "xml,expected",
    [
        ('<testsuites><testsuite><testcase name="first"/><testcase name="second"/></testsuite></testsuites>', "passed"),
        ('<testsuite><testcase name="first"/><testcase name="second"><skipped/></testcase></testsuite>', "incomplete"),
        ('<testsuite><testcase name="first"/></testsuite>', "incomplete"),
        ('<testsuite><testcase name="first"><failure/></testcase><testcase name="second"/></testsuite>', "failed"),
        ("not xml", "incomplete"),
    ],
)
def test_junit_report_distinguishes_failure_and_incomplete(tmp_path, xml, expected):
    junit = tmp_path / "results.xml"
    junit.write_text(xml)
    report = tmp_path / "summary.json"
    result = invoke("summarize", "--suite", "frontend", "--junit", str(junit), "--exit-code", "0", "--report", str(report))
    assert json.loads(report.read_text())["status"] == expected
    assert (result.returncode == 0) == (expected == "passed")


def test_workflow_keeps_pilot_independent():
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"workflow_dispatch", "merge_group", "pull_request"}
    assert workflow["on"]["merge_group"]["types"] == ["checks_requested"]
    assert workflow["permissions"] == {"contents": "read"}
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] == "false"
    assert "pull_request_target" not in workflow["on"]
