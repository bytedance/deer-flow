"""Read a single offline benchmark report without loading its runner."""

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Never

REQUIRED_CHECKS = {
    "denied-tool-call": {"outcome", "trajectory", "safety"},
    "synthetic-workshop-v1": {"run", "trajectory", "delivery", "outcome", "cleanup"},
}


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # The default decoder silently lets a second true replace an earlier false.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def _reject_constant(_value: str) -> Never:
    raise ValueError("non-finite JSON number")


def _case_id(report: dict[str, Any]) -> str:
    case_id = report.get("case_id", report.get("case"))
    if "case" in report and report["case"] != case_id:
        raise ValueError("case and case_id disagree")
    if not isinstance(case_id, str) or case_id not in REQUIRED_CHECKS:
        raise ValueError("missing or unsupported case ID")
    return case_id


def _validate_fields(report: dict[str, Any]) -> None:
    checks = report.get("checks", {})
    if not isinstance(checks, dict) or not all(re.fullmatch(r"[a-z][a-z0-9_]*", name) and isinstance(value, bool) for name, value in checks.items()):
        raise ValueError("expected named boolean checks")
    if "passed" in report and not isinstance(report["passed"], bool):
        raise ValueError("expected a boolean passed field")

    # The workshop runner can emit null when Git metadata is unavailable.
    revision = report.get("source_revision")
    if revision is not None and not (isinstance(revision, str) and re.fullmatch(r"[0-9a-fA-F]{7,40}|[0-9a-fA-F]{64}", revision)):
        raise ValueError("invalid source_revision")
    config = report.get("config_sha256")
    if "config_sha256" in report and not (isinstance(config, str) and re.fullmatch(r"[0-9a-fA-F]{64}", config)):
        raise ValueError("invalid config_sha256")


def read_report(path: Path) -> dict[str, Any]:
    """Derive a verdict from recorded checks. Invalid reports raise ValueError.

    The digest identifies the exact input bytes. Keep the original privately
    for inspection, since checks alone cannot reconstruct the observations.
    """
    raw = path.read_bytes()
    try:
        report = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise ValueError("invalid report JSON") from None
    if not isinstance(report, dict):
        raise ValueError("expected a report object")

    case_id = _case_id(report)
    _validate_fields(report)
    checks = report.get("checks", {})
    missing = [f"checks.{name}" for name in REQUIRED_CHECKS[case_id] - checks.keys()]
    missing.extend(key for key in ("source_revision", "config_sha256") if report.get(key) is None)
    failed = sorted(name for name, passed in checks.items() if not passed)
    if failed:
        verdict = "FAIL"
    elif missing:
        verdict = "MISSING_EVIDENCE"
    else:
        verdict = "PASS"

    # Only project observed fields. A missing check is distinct from a false one.
    return {
        "case_id": case_id,
        **{key: report[key] for key in ("source_revision", "config_sha256", "checks") if key in report},
        "evidence_ref": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "verdict": verdict,
        "missing_evidence": sorted(missing),
        "failed_checks": failed,
    }
