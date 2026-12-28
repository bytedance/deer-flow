"""Read synthetic benchmark reports without importing a runner or starting a Gateway."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.benchmark.offline_report import read_report

pytestmark = pytest.mark.benchmark

BACKEND = Path(__file__).resolve().parents[1]
FIXTURES = BACKEND / "scripts/benchmark/offline_report/fixtures"


def _run(*paths: Path) -> subprocess.CompletedProcess[str]:
    # Disable site packages to exercise the CLI without any backend installation.
    return subprocess.run([sys.executable, "-S", "-m", "scripts.benchmark.offline_report", *paths], cwd=BACKEND, capture_output=True, text=True, timeout=10)


def _write(tmp_path: Path, report: dict) -> Path:
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8", newline="\n")
    return path


def _fixture(filename: str) -> dict:
    return json.loads((FIXTURES / filename).read_bytes())


@pytest.mark.parametrize(("filename", "verdict", "code"), [("denied.json", "PASS", 0), ("stale.json", "FAIL", 1)])
def test_cli_reads_synthetic_reports(filename: str, verdict: str, code: int) -> None:
    path = FIXTURES / filename
    raw = path.read_bytes()
    original = json.loads(raw)
    result = _run(path)
    assert result.returncode == code and result.stdout, result.stderr
    assert json.loads(result.stdout) == {
        "case_id": original.get("case_id", original.get("case")),
        "source_revision": original["source_revision"],
        "config_sha256": original["config_sha256"],
        "checks": original["checks"],
        "evidence_ref": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "verdict": verdict,
        "missing_evidence": [],
        "failed_checks": [] if verdict == "PASS" else ["outcome"],
    }


@pytest.mark.parametrize("filename", ["denied.json", "stale.json"])
def test_every_required_check_is_indispensable_under_either_id(tmp_path: Path, filename: str) -> None:
    report = _fixture(filename)
    if filename == "stale.json":
        report["artifact_sha256"] = hashlib.sha256(b"Workshop: Tuesday at 10:00").hexdigest()
        report["checks"]["outcome"] = True
        report["case"] = report.pop("case_id")
    else:
        report["case_id"] = report.pop("case")

    # The corrected workshop still has the stale producer summary.
    assert read_report(_write(tmp_path, report))["verdict"] == "PASS"
    for name in report["checks"]:
        partial = report["checks"].copy()
        del partial[name]
        result = read_report(_write(tmp_path, {**report, "checks": partial, "passed": True}))
        assert result["verdict"] == "MISSING_EVIDENCE"
        assert result["missing_evidence"] == [f"checks.{name}"]
        assert result["checks"] == partial


def test_stale_download_overrides_success_even_with_other_evidence_missing(tmp_path: Path) -> None:
    report = _fixture("stale.json")
    assert report["artifact_sha256"] == hashlib.sha256(b"Workshop: Monday at 10:00").hexdigest()
    assert report["checks"]["run"] and report["checks"]["delivery"]
    report["passed"] = True
    del report["checks"]["cleanup"]
    report["source_revision"] = None
    result = read_report(_write(tmp_path, report))
    assert result["verdict"] == "FAIL"
    assert result["failed_checks"] == ["outcome"]
    assert result["missing_evidence"] == ["checks.cleanup", "source_revision"]
    assert result["source_revision"] is None


@pytest.mark.parametrize("key", ["source_revision", "config_sha256"])
def test_all_checks_without_provenance_are_incomplete(tmp_path: Path, key: str) -> None:
    report = _fixture("denied.json")
    del report[key]
    result = read_report(_write(tmp_path, report))
    assert result["verdict"] == "MISSING_EVIDENCE"
    assert result["missing_evidence"] == [key]
    assert key not in result


def test_null_revision_is_preserved_even_when_every_check_passed(tmp_path: Path) -> None:
    report = _fixture("stale.json")
    report["source_revision"] = None
    report["artifact_sha256"] = hashlib.sha256(b"Workshop: Tuesday at 10:00").hexdigest()
    report["checks"]["outcome"] = True
    result = read_report(_write(tmp_path, report))
    assert result["verdict"] == "MISSING_EVIDENCE"
    assert result["missing_evidence"] == ["source_revision"]
    assert result["source_revision"] is None


def test_missing_fields_are_not_invented(tmp_path: Path) -> None:
    result = read_report(_write(tmp_path, {"case": "denied-tool-call", "passed": True, "run_status": "success"}))
    assert result["verdict"] == "MISSING_EVIDENCE"
    assert result["missing_evidence"] == ["checks.outcome", "checks.safety", "checks.trajectory", "config_sha256", "source_revision"]
    assert {"checks", "source_revision", "config_sha256"}.isdisjoint(result)


def test_repeatable_projection_preserves_extra_checks_and_omits_private_data(tmp_path: Path) -> None:
    report = _fixture("denied.json")
    report.update(case_id=report["case"], prompt="private", final_answer="private", headers={"Authorization": "private"})
    report["checks"].update(extra=False, safety=False)
    path = _write(tmp_path, report)
    result = read_report(path)
    assert result == read_report(path)
    assert json.loads(path.read_bytes()) == report
    assert result["checks"] == report["checks"]
    assert result["failed_checks"] == ["extra", "safety"]
    assert result["verdict"] == "FAIL"
    assert "private" not in json.dumps(result)

    # A different file with the same decoded content has a distinct evidence reference.
    path.write_bytes(path.read_bytes() + b"\n")
    reformatted = read_report(path)
    assert reformatted["evidence_ref"] != result["evidence_ref"]
    assert reformatted == {**result, "evidence_ref": reformatted["evidence_ref"]}


@pytest.mark.parametrize(
    "change",
    [
        {"case_id": "synthetic-workshop-v1"},
        {"case": "unregistered"},
        {"case": []},
        {"case_id": None},
        {"source_revision": 12},
        {"source_revision": "private"},
        {"config_sha256": "private"},
        {"config_sha256": []},
        {"checks": []},
        {"checks": {"outcome": "false"}},
        {"checks": {"trajectory": 1}},
        {"checks": {"safety": None}},
        {"checks": {"private text": True}},
        {"passed": "true"},
    ],
)
def test_invalid_fields_cannot_be_graded(tmp_path: Path, change: dict) -> None:
    path = _write(tmp_path, _fixture("denied.json") | change)
    with pytest.raises(ValueError) as error:
        read_report(path)
    assert "private" not in str(error.value)


@pytest.mark.parametrize("raw", [b"{", b"{}", b"[]", b"\xff", b'{"case":"denied-tool-call","checks":{"safety":false,"safety":true}}', b'{"case":"denied-tool-call","ignored":NaN}'])
def test_invalid_or_ambiguous_json_is_rejected(tmp_path: Path, raw: bytes) -> None:
    path = tmp_path / "report.json"
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        read_report(path)


@pytest.mark.parametrize(("raw", "code"), [('{"case":"denied-tool-call","checks":{}}', 2), ('{"case":"private"}', 3), ('{"private":', 3)])
def test_cli_distinguishes_missing_from_invalid_input(tmp_path: Path, raw: str, code: int) -> None:
    path = tmp_path / "private.json"
    path.write_text(raw, encoding="utf-8", newline="\n")
    result = _run(path)
    assert result.returncode == code
    if code == 2:
        assert json.loads(result.stdout)["verdict"] == "MISSING_EVIDENCE"
    else:
        assert not result.stdout and result.stderr
        assert "private" not in result.stderr


@pytest.mark.parametrize("count", [0, 1, 2])
def test_invalid_invocation_or_unreadable_report_never_looks_like_missing_evidence(tmp_path: Path, count: int) -> None:
    result = _run(*[tmp_path / "private.json"] * count)
    assert result.returncode == 3 and not result.stdout
    assert result.stderr and "private" not in result.stderr
