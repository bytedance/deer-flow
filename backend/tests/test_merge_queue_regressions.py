"""Report-only merge queue regression pilot contracts."""

import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/merge_queue_regressions.py"
MANIFEST = ROOT / ".github/merge-queue-regressions.json"
WORKFLOW = ROOT / ".github/workflows/merge-queue-regressions.yml"
FRONTEND_TITLES = [item["selector"] for item in json.loads(MANIFEST.read_text())["frontend"]["selectors"]]


def frontend_junit(titles, outcomes=None):
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite")
    for index, title in enumerate(titles):
        case = ET.SubElement(
            suite,
            "testcase",
            {"name": title, "classname": "settings-model-sync.spec.ts"},
        )
        if outcome := (outcomes or {}).get(index):
            ET.SubElement(case, outcome)
    return ET.tostring(root, encoding="unicode")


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
        (["README.md", "frontend/src/__pilot_fixture__.ts"], True),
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
        (frontend_junit(FRONTEND_TITLES), "passed"),
        (frontend_junit(FRONTEND_TITLES[::-1]), "passed"),
        (frontend_junit(FRONTEND_TITLES, {1: "skipped"}), "incomplete"),
        (frontend_junit(FRONTEND_TITLES[:1]), "incomplete"),
        (frontend_junit(FRONTEND_TITLES, {0: "failure"}), "failed"),
        (frontend_junit(FRONTEND_TITLES, {0: "error"}), "failed"),
        ("not xml", "incomplete"),
    ],
)
def test_junit_report_distinguishes_failure_and_incomplete(tmp_path, xml, expected):
    junit = tmp_path / "results.xml"
    junit.write_text(xml, encoding="utf-8")
    report = tmp_path / "summary.json"
    result = invoke(
        "summarize",
        "--suite",
        "frontend",
        "--junit",
        str(junit),
        "--exit-code",
        "0",
        "--report",
        str(report),
    )
    summary = json.loads(report.read_text())
    assert summary["status"] == expected
    if expected == "passed":
        assert summary["case_identity_matches"] is True
    assert (result.returncode == 0) == (expected == "passed")


@pytest.mark.parametrize(
    "titles",
    [
        [FRONTEND_TITLES[0], "restored: " + FRONTEND_TITLES[0]],
        [FRONTEND_TITLES[0], FRONTEND_TITLES[0]],
        [FRONTEND_TITLES[0], "unrelated test"],
        [FRONTEND_TITLES[0], ""],
    ],
)
def test_frontend_report_with_right_count_but_wrong_identities_is_incomplete(tmp_path, titles):
    junit = tmp_path / "results.xml"
    junit.write_text(frontend_junit(titles), encoding="utf-8")
    report = tmp_path / "summary.json"
    result = invoke(
        "summarize",
        "--suite",
        "frontend",
        "--junit",
        str(junit),
        "--exit-code",
        "0",
        "--report",
        str(report),
    )
    summary = json.loads(report.read_text())
    assert summary["reported_cases"] == summary["baseline_cases"] == 2
    assert summary["status"] == "incomplete"
    assert summary["case_identity_matches"] is False
    assert summary["reported_case_names"] == titles
    assert result.returncode != 0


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


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable Git shim")
def test_report_checks_exact_checkout_in_ci_container(tmp_path, monkeypatch):
    """A checkout owned by another UID needs an explicit, scoped safe.directory."""
    import os

    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    shim = tmp_path / "git"
    shim.write_text(
        f"#!{sys.executable}\nimport sys\nexpected = ['-c', 'safe.directory={ROOT}', 'rev-parse', 'HEAD']\nif sys.argv[1:] != expected:\n    print('fatal: detected dubious ownership', file=sys.stderr)\n    sys.exit(128)\nprint({head!r})\n"
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(ROOT))
    monkeypatch.setenv("GITHUB_SHA", head)
    junit = tmp_path / "results.xml"
    junit.write_text(frontend_junit(FRONTEND_TITLES), encoding="utf-8")
    report = tmp_path / "summary.json"
    args = ("summarize", "--suite", "frontend", "--junit", str(junit), "--exit-code", "0", "--report", str(report))
    result = invoke(*args)
    assert result.returncode == 0, result.stderr
    assert json.loads(report.read_text())["candidate_sha"] == head

    # Even in CI, a different workspace must not authorize another directory.
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    result = invoke(*args)
    assert result.returncode != 0
    assert "dubious ownership" in result.stderr


def test_candidate_mismatch_still_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    report = tmp_path / "plan.json"
    result = invoke("plan", "--event", "merge_group", "--report", str(report))
    assert result.returncode != 0
    assert "checkout does not match the event candidate SHA" in result.stderr
    assert not report.exists()
