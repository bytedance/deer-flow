"""Report-only test impact pilot for the Gateway suggestions route.

Run from a checked-out PR merge commit; do not use this report to select tests.
Grimp scans production imports; test files (not a Python package) are parsed
without importing them. Historical timings are estimates, not CI measurements.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import math
import re
import subprocess
import sys
import time
from pathlib import Path

PILOT_PATH = "backend/app/gateway/routers/suggestions.py"
PILOT_MODULE = "app.gateway.routers.suggestions"
PACKAGE_ROOTS = ("backend", "backend/packages/harness", "backend/packages/extension-api")
PACKAGES = ("app", "deerflow", "deerflow_extension_api")
LIMITATIONS = [
    "Report only: no test selection or CI gating.",
    "Import graph includes conservative package initializers and test helper references.",
    "Implicit pytest fixture dependencies and arbitrary dynamic imports are not yet validated.",
    "Timing estimates use the committed historical node-ID baseline, not actual runner minutes.",
]
DOTTED = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+(?::[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)?\Z")


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], encoding="utf-8").strip()


def changes(repo: Path, base: str, commit: str) -> list[dict[str, str]]:
    raw = subprocess.check_output(["git", "-C", str(repo), "diff", "--name-status", "-z", "--no-renames", base, commit])
    fields = raw.decode("utf-8", errors="strict").split("\0")
    if fields[-1] != "" or len(fields) % 2 != 1:
        raise ValueError("invalid Git change list")
    return [{"status": fields[i], "path": fields[i + 1]} for i in range(0, len(fields) - 1, 2)]


def graph_dependents(repo: Path) -> tuple[set[str], set[str]]:
    # Grimp discovers modules from paths, not by importing application code.
    # In Grimp terminology *downstream* modules import the requested module.
    for root in reversed(PACKAGE_ROOTS):
        sys.path.insert(0, str(repo / root))
    try:
        import grimp

        graph = grimp.build_graph(*PACKAGES, cache_dir=None)
        if PILOT_MODULE not in graph.modules:
            raise ValueError("pilot module missing from graph")
        return graph.find_downstream_modules(PILOT_MODULE) | {PILOT_MODULE}, set(graph.modules)
    finally:
        del sys.path[: len(PACKAGE_ROOTS)]


def module_name(path: Path, tests: Path) -> str:
    parts = list(path.relative_to(tests).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(["tests", *parts])


def references(path: Path, tests: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    package = module_name(path, tests)
    if path.name != "__init__.py":
        package = package.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            source = node.module or ""
            if node.level:
                try:
                    source = importlib.util.resolve_name("." * node.level + source, package)
                except ImportError:
                    continue
            if source:
                names.add(source)
                names.update(f"{source}.{alias.name}" for alias in node.names if alias.name != "*")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and DOTTED.fullmatch(node.value):
            # Literal patch/import/uvicorn targets; computed strings remain unknown.
            names.add(node.value.replace(":", "."))
    return names


def matches(names: set[str], targets: set[str]) -> bool:
    for name in names:
        while name:
            if name in targets:
                return True
            name = name.rpartition(".")[0]
    return False


def impacted_tests(repo: Path, impacted: set[str]) -> tuple[list[str], int, list[str]]:
    tests = repo / "backend/tests"
    sources: dict[Path, set[str]] = {}
    reasons: set[str] = set()
    for path in sorted(tests.rglob("*.py")):
        # A fork may add symlinks. The pilot reads only regular test sources.
        if path.is_symlink() or not path.is_file():
            reasons.add("test_source_unreadable")
            continue
        try:
            sources[path] = references(path, tests)
        except (OSError, UnicodeError, SyntaxError):
            reasons.add("test_source_unreadable")

    test_files = {path for path in sources if path.name.startswith("test_")}
    selected = set()
    targets = set(impacted)
    # Include static test-helper chains in both qualified and pytest's
    # unqualified import forms. No test or helper code is imported/executed.
    while True:
        added = {path for path, names in sources.items() if path not in selected and matches(names, targets)}
        if not added:
            break
        selected.update(added)
        for path in added:
            name = module_name(path, tests)
            targets.update((name, name.removeprefix("tests.")))
            if path.name == "conftest.py":
                reasons.add("affected_conftest")
                selected.update(test for test in test_files if test.is_relative_to(path.parent))
    return sorted(path.relative_to(repo / "backend").as_posix() for path in selected & test_files), len(test_files), sorted(reasons)


def history(repo: Path, candidates: list[str]) -> dict:
    raw = (repo / "backend/.test_durations").read_bytes()
    records = json.loads(raw)
    if not isinstance(records, dict) or not records:
        raise ValueError("expected nonempty historical timings")
    candidate_files = set(candidates)
    baseline_files = set()
    baseline_seconds = 0.0
    candidate_seconds = 0.0
    candidate_cases = 0
    for node_id, seconds in records.items():
        if not isinstance(node_id, str) or "::" not in node_id or isinstance(seconds, bool) or not isinstance(seconds, (float, int)) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError("invalid historical timing")
        file = node_id.split("::", 1)[0]
        baseline_files.add(file)
        baseline_seconds += seconds
        if file in candidate_files:
            candidate_seconds += seconds
            candidate_cases += 1
    return {
        "baseline_sha256": hashlib.sha256(raw).hexdigest(),
        "baseline_test_files": len(baseline_files),
        "baseline_test_cases": len(records),
        "baseline_seconds": round(baseline_seconds, 3),
        "candidate_timed_files": len(candidate_files & baseline_files),
        "candidate_test_cases": candidate_cases,
        "candidate_seconds": round(candidate_seconds, 3),
        "untimed_candidate_files": sorted(candidate_files - baseline_files),
        "estimated_savings_seconds": round(baseline_seconds - candidate_seconds, 3),
    }


def report(repo: Path, base: str, commit: str, head: str) -> dict:
    result = {
        "schema_version": 1,
        "report_only": True,
        "test_selection_enabled": False,
        "head_sha": head,
        "analysis_commit": commit,
        "base_sha": base,
        "pilot_path": PILOT_PATH,
        "status": "not_applicable",
        "changed_paths": [],
        "impacted_modules": [],
        "graph_module_count": None,
        "candidate_test_files": [],
        "source_test_file_count": None,
        "fallback_reasons": [],
        "history": None,
        "limitations": LIMITATIONS,
    }
    try:
        changed = changes(repo, base, commit)
    except (OSError, ValueError, subprocess.SubprocessError):
        result.update(status="full_suite_fallback", fallback_reasons=["change_list_unavailable"])
        return result
    result["changed_paths"] = changed
    target = next((entry for entry in changed if entry["path"] == PILOT_PATH), None)
    if target is None:
        return result
    if target["status"] != "M":
        result.update(status="full_suite_fallback", fallback_reasons=["pilot_path_not_modified"])
        return result
    reasons = set()
    try:
        impacted, graph_modules = graph_dependents(repo)
        result["impacted_modules"] = sorted(impacted)
        result["graph_module_count"] = len(graph_modules)
        candidates, source_count, test_reasons = impacted_tests(repo, impacted)
        result["candidate_test_files"] = candidates
        result["source_test_file_count"] = source_count
        reasons.update(test_reasons)
    except Exception as error:
        # The report must not become a test gate. Record the type, not
        # exception text (which may contain untrusted paths/content).
        result.update(status="full_suite_fallback", fallback_reasons=["analysis_failed"], analysis_error_type=type(error).__name__)
        return result
    eligible = {PILOT_PATH, *(f"backend/{file}" for file in candidates)}
    if any(entry["path"] not in eligible or entry["status"] != "M" for entry in changed):
        reasons.add("unvalidated_changed_paths")
    if not candidates:
        reasons.add("no_candidate_tests")
    try:
        result["history"] = history(repo, candidates)
    except (OSError, ValueError, OverflowError):
        reasons.add("historical_timings_unavailable")
    result["fallback_reasons"] = sorted(reasons)
    result["status"] = "full_suite_fallback" if reasons else "pilot_candidate"
    return result


def render_summary(data: dict) -> str:
    lines = [
        "## Grimp test impact pilot (suggestions route)",
        "",
        "**Report only.** The normal CI matrix is unchanged; no tests are skipped by this report.",
        "",
        f"- Status: `{data['status']}`",
        f"- PR head: `{data['head_sha']}`",
        f"- Analysis commit: `{data['analysis_commit']}`",
        f"- Import graph modules: {data['graph_module_count']}",
        f"- Impacted modules: {len(data['impacted_modules'])}",
        f"- Candidate test files: {data['candidate_test_file_count']} / {data['source_test_file_count']}",
        f"- Analysis time: {data['analysis_seconds']:.3f} seconds",
    ]
    if data["fallback_reasons"]:
        lines.append("- Fallback: " + ", ".join(data["fallback_reasons"]))
    if timing := data["history"]:
        lines.extend(
            [
                f"- Historical test cases: {timing['candidate_test_cases']} / {timing['baseline_test_cases']}",
                f"- Historical test seconds: {timing['candidate_seconds']:.1f} / {timing['baseline_seconds']:.1f}",
                f"- Hypothetical savings: {timing['estimated_savings_seconds']:.1f} historical test seconds (not runner minutes)",
                f"- Untimed candidate files: {len(timing['untimed_candidate_files'])}",
            ]
        )
    lines.extend(["", *[f"- {item}" for item in LIMITATIONS], ""])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--base-ref", required=True)
    parser.add_argument("--pr-head-sha", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args()
    commit = git(args.repo, "rev-parse", "HEAD")
    base = git(args.repo, "rev-parse", "--verify", args.base_ref)
    # Record the actual checkout and the PR head separately: CI tests its merge
    # commit, and the head must be that commit or its second parent.
    head = args.pr_head_sha
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        parser.error("expected full PR head SHA")
    if head != commit and git(args.repo, "rev-parse", "--verify", "HEAD^2") != head:
        parser.error("PR head does not match checkout")
    started = time.monotonic()
    data = report(args.repo.resolve(), base, commit, head)
    data["analysis_seconds"] = round(time.monotonic() - started, 3)
    data["candidate_test_file_count"] = len(data["candidate_test_files"])
    args.output.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    summary = render_summary(data)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write(summary)
    print(summary)


if __name__ == "__main__":
    main()
