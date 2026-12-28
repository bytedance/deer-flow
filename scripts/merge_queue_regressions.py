#!/usr/bin/env python3
"""Run and report the non-required Merge Queue regression sample.

Requires only the Python standard library for planning and result reporting.
Never changes branches, writes GitHub statuses, or replaces the full suite.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / ".github/merge-queue-regressions.json"


def manifest():
    raw = MANIFEST.read_bytes()
    data = json.loads(raw)
    if data["schema_version"] != 1:
        raise ValueError("unsupported manifest version")
    for suite in ("backend", "frontend"):
        item = data[suite]
        selectors = [entry["selector"] for entry in item["selectors"]]
        if not selectors or len(set(selectors)) != len(selectors) or any(not value or value.startswith("-") for value in selectors):
            raise ValueError(f"invalid {suite} selectors")
        if item["baseline_cases"] < len(selectors):
            raise ValueError(f"invalid {suite} baseline count")
    return data, hashlib.sha256(raw).hexdigest()


def git(*args):
    command = ["git"]
    workspace = os.environ.get("GITHUB_WORKSPACE")
    if os.environ.get("GITHUB_ACTIONS") == "true" and workspace and Path(workspace).resolve() == ROOT:
        # Container jobs may run as a different UID from actions/checkout.
        # Trust only this verified checkout for this Git invocation, never a
        # wildcard or a persistent global configuration. Still compare HEAD.
        command.extend(["-c", f"safe.directory={ROOT}"])
    return subprocess.check_output([*command, *args], cwd=ROOT)


def candidate_sha():
    head = git("rev-parse", "HEAD").decode().strip()
    if os.environ.get("GITHUB_SHA") and os.environ["GITHUB_SHA"] != head:
        raise ValueError("checkout does not match the event candidate SHA")
    return head


def frontend_scope(paths):
    if not paths:
        return {"frontend": True, "reason": "unknown-diff"}
    # Only skip when every path is confidently ordinary prose. In particular,
    # backend changes and unknown files may indirectly affect model selection.
    ordinary = all(re.fullmatch(r"(README(?:_[a-z]+)?|CHANGELOG(?:_zh)?)\.md", path) or (path.startswith("docs/guide/") and path.endswith(".md") and not path.endswith("/AGENTS.md")) for path in paths)
    return {"frontend": not ordinary, "reason": "ordinary-docs-only" if ordinary else "model-impact-not-excluded"}


def plan(event, base_sha):
    head = candidate_sha()
    paths = None
    if event in ("merge_group", "pull_request") and re.fullmatch(r"[0-9a-f]{40}", base_sha or ""):
        try:
            # --no-renames includes both sides of a rename. A group diff is the
            # whole combination against its base, not merely the last PR.
            git("merge-base", "--is-ancestor", base_sha, head)
            raw = git("diff", "--name-only", "--no-renames", "-z", base_sha, head)
            paths = [name.decode("utf-8") for name in raw.split(b"\0") if name]
        except (subprocess.CalledProcessError, UnicodeError):
            pass
    data, digest = manifest()
    return {
        "schema_version": 1,
        "event": event,
        "candidate_sha": head,
        "base_sha": base_sha or None,
        "manifest_sha256": digest,
        "changed_paths": paths,
        "backend": True,
        "baseline_cases": {suite: data[suite]["baseline_cases"] for suite in ("backend", "frontend")},
        **frontend_scope(paths),
    }


def summarize(suite, junit, exit_code):
    data, digest = manifest()
    cases = []
    try:
        root = ET.parse(junit).getroot()
        cases = list(root.iter("testcase"))
    except (OSError, ET.ParseError):
        pass
    failures = sum(case.find("failure") is not None or case.find("error") is not None for case in cases)
    skipped = sum(case.find("skipped") is not None for case in cases)
    baseline = data[suite]["baseline_cases"]
    identity_evidence = {}
    if suite == "frontend":
        # Playwright's grep matches the combined file/project/title string.
        # A suffix collision can produce the right count but the wrong cases.
        # Compare the exact JUnit titles as multisets, including duplicates.
        expected_names = [item["selector"] for item in data[suite]["selectors"]]
        reported_names = [case.get("name", "") for case in cases]
        identity_evidence = {
            "expected_case_names": expected_names,
            "reported_case_names": reported_names,
            "case_identity_matches": Counter(reported_names) == Counter(expected_names),
        }
    # A count or identity mismatch is evidence that the sample needs
    # maintenance, not evidence that production is broken. Never call it a pass.
    incomplete = exit_code or len(cases) != baseline or skipped or not identity_evidence.get("case_identity_matches", True)
    status = "failed" if failures else "incomplete" if incomplete else "passed"
    return {
        "schema_version": 1,
        "candidate_sha": candidate_sha(),
        "event": os.environ.get("GITHUB_EVENT_NAME", "local"),
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "manifest_sha256": digest,
        "suite": suite,
        "baseline_cases": baseline,
        "reported_cases": len(cases),
        "failed_cases": failures,
        "skipped_cases": skipped,
        "passed_cases": sum(all(case.find(tag) is None for tag in ("failure", "error", "skipped")) for case in cases),
        "exit_code": exit_code,
        "status": status,
        **identity_evidence,
    }


def write_report(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def run_suite(suite, junit, report):
    candidate_sha()  # Fail before spending runner time on the wrong checkout.
    data, _ = manifest()
    selectors = [item["selector"] for item in data[suite]["selectors"]]
    junit = junit.resolve()
    junit.parent.mkdir(parents=True, exist_ok=True)
    # Never reuse a stale XML file after a failed invocation.
    junit.unlink(missing_ok=True)
    if suite == "backend":
        command = ["uv", "run", "--no-sync", "python", "-m", "pytest", "-q", "-ra", "--tb=short", f"--junitxml={junit}", *selectors]
        env = None
    else:
        # Select title suffixes (Playwright includes the file name and project
        # before them). summarize() verifies exact reported titles and counts.
        grep = "(?:" + "|".join(re.escape(title) for title in selectors) + ")$"
        command = ["pnpm", "exec", "playwright", "test", data[suite]["path"], "--grep", grep, "--workers=1", "--retries=0", "--reporter=github,junit"]
        env = {**os.environ, "PLAYWRIGHT_JUNIT_OUTPUT_FILE": str(junit), "SKIP_ENV_VALIDATION": "1"}
    start = time.monotonic()
    try:
        code = subprocess.run(command, cwd=ROOT / suite, env=env, check=False).returncode
    except OSError as exc:
        print(f"Cannot start {suite} runner: {exc}")
        code = 127
    result = summarize(suite, junit, code)
    result["runner_seconds"] = round(time.monotonic() - start, 3)
    write_report(report, result)
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "passed" else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    scope = sub.add_parser("scope")
    scope.add_argument("--paths-json", required=True)
    planning = sub.add_parser("plan")
    planning.add_argument("--event", required=True)
    planning.add_argument("--base-sha", default="")
    planning.add_argument("--report", required=True, type=Path)
    for name in ("run", "summarize"):
        runner = sub.add_parser(name)
        runner.add_argument("--suite", required=True, choices=["backend", "frontend"])
        runner.add_argument("--junit", required=True, type=Path)
        runner.add_argument("--report", required=True, type=Path)
        if name == "summarize":
            runner.add_argument("--exit-code", required=True, type=int)
    args = parser.parse_args()
    if args.command == "scope":
        print(json.dumps(frontend_scope(json.loads(args.paths_json))))
        return 0
    if args.command == "plan":
        result = plan(args.event, args.base_sha)
        write_report(args.report, result)
        print("frontend=" + str(result["frontend"]).lower())
        return 0
    if args.command == "run":
        return run_suite(args.suite, args.junit, args.report)
    result = summarize(args.suite, args.junit, args.exit_code)
    write_report(args.report, result)
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
