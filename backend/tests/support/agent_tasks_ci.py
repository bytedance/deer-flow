"""Repository CI policy for the two public, no-provider Agent Tasks checks.

Run with PYTHONPATH=.:tests from backend. Keep raw CLI output and the archive
private. The only stdout is an allowlisted JSON summary for the workflow.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

from scripts.benchmark.agent_tasks.core.archive import _fingerprint
from scripts.benchmark.agent_tasks.core.config import SCRIPTED_MODEL_USE

TASKS = {"smoke": {"deliver-csv-summary"}, "compaction-observation": {"compaction-single", "compaction-none"}}
STAGES = ["validate", "plan", "run", "grade", "report"]
CLEAN = hashlib.sha256(b"").hexdigest()


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _compaction(report: dict) -> None:
    """The task grades both arms alike. The experiment owns the expected difference."""
    coverage = [r for r in report.get("observations", []) if r["evidence"] == "context_compaction.v1" and r["rep"] == 1]
    observed = {(row["task_id"], row["arm"]): row for row in coverage}
    _require(len(coverage) == len(observed) == 4, "incomplete compaction coverage")
    for row in report["trial_checks"]:
        task, arm = row["task_id"], row["arm"]
        active = task == "compaction-single"
        _require((task, arm) in observed, "missing compaction coverage")
        event = observed[task, arm]
        status = "observed" if active else "no_events_confirmed"
        _require(event["status"] == status and event["expected"] == event["records"] == int(active), "missing compaction coverage")
        if active:
            expected = {"sources.compactions": 1, "sources.turn": 3, "summary-request.summary_calls": 1, "summary-request.template_markers.active_user_requirements": int(arm == "treatment")}
        else:
            expected = {"no-compaction.compactions": 0, "no-summary-call.summary_calls": 0}
        _require(all(type(row["facts"].get(k)) is int and row["facts"][k] == value for k, value in expected.items()), "unexpected compaction or missing template marker")


def verify_pipeline(root: Path, document: dict, name: str, expected_head: str) -> dict:
    """Follow this invocation's report event. Never pick a directory by age or index position."""
    events = document["events"]
    _require([e["stage"] for e in events] == STAGES and all(e["exit"] == 0 and e["status"] == "complete" and e["batch"] == "smoke" for e in events), "incomplete pipeline stage")
    validation, plan, run, grade, report = events
    _require(Path(document["archive"]).resolve() == root.resolve() and validation["experiment"] == plan["experiment"] == name, "unexpected pipeline")
    _require(all(re.fullmatch("[0-9a-f]{32}", e["id"]) for e in events), "invalid event ID")
    _require(plan["id"] == run["design"] == run["run"] == grade["run"] == report["run"] and run["id"] == grade["run_event"] == report["run_event"], "wrong run")
    _require(plan["execution_id"] == run["execution_id"] == grade["execution_id"] == report["execution_id"] and not run["live"], "wrong execution")
    _require(grade["id"] == grade["grade"] == report["grade"] and grade["sha256"] == report["grade_sha256"] and grade["grader_source"] == "staged", "wrong grade")
    _require(run["sha256"] == grade["evidence_sha256"] == report["evidence_sha256"], "different evidence")
    for folder, key, event in (("designs", plan["id"], plan), ("runs", run["run"], run), ("grades", grade["id"], grade), ("reports", report["id"], report)):
        _require(_fingerprint(root / folder / key) == event["sha256"], f"{folder} digest mismatch")

    data = json.loads((root / "reports" / report["id"] / "report.json").read_text(encoding="utf-8"))
    meta, exp, pairs = data["archive"], data["experiment"], data["paired"]
    _require(meta["report"] == report["id"] and all(meta[key] == report[key] for key in ("run", "grade", "grade_sha256", "execution_id", "evidence_sha256", "batch")), "wrong report version")
    _require(exp["git_head"] == expected_head and exp["git_diff_sha256"] == CLEAN, "revision mismatch or dirty checkout")
    _require(exp["name"] == name and exp["batch"] == "smoke" and exp["execution_id"] == report["execution_id"] and exp["model"]["use"] == SCRIPTED_MODEL_USE, "unexpected experiment")
    expected = {(task, arm, 1) for task in TASKS[name] for arm in ("control", "treatment")}
    checks = data["trial_checks"]
    count = len(TASKS[name])
    _require(len(checks) == len(expected) == run["completed"] == plan["planned"] and {(r["task_id"], r["arm"], r["rep"]) for r in checks} == expected, "incomplete trial coverage")
    coverage = (report["pairs"], report["cost_pairs"], pairs["planned_pairs"], pairs["pairs_with_trials"], pairs["pairs"], pairs["cost_pairs"])
    _require(not data["unexpected_rows"] and not pairs["excluded_pairs"] and pairs["cost_excluded_pairs"] == 0 and all(type(n) is int and n == count for n in coverage), "incomplete pair or usage coverage")
    _require(grade["passed"] == len(expected) and all(r["included"] and r["triage"] == "behavior" and r["passed"] is True for r in checks), "scripted outcome failed")
    # These smoke tasks expect every row to pass. An internally consistent digest
    # alone cannot catch an error in the report's aggregation.
    for arm in ("control", "treatment"):
        passes, rate = pairs[f"{arm}_passes"], pairs[f"{arm}_pass_rate"]
        _require(type(passes) is int and passes == count and type(rate) in (int, float) and rate == 1, "inconsistent aggregate pass rate")
    delta = pairs["pass_rate_delta_pp"]
    _require(type(delta) in (int, float) and delta == 0, "inconsistent aggregate delta")
    summary = {"experiment": name, "report": report["id"], "pairs": pairs["pairs"], "cost_pairs": pairs["cost_pairs"]}
    if name == "compaction-observation":
        _compaction(data)
        summary["active_user_requirements"] = {r["arm"]: r["facts"]["summary-request.template_markers.active_user_requirements"] for r in checks if r["task_id"] == "compaction-single"}
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--expected-head", required=True)
    args = parser.parse_args()
    root = args.archive.resolve()
    summaries = []
    for name in TASKS:
        module = "scripts.benchmark.agent_tasks" if name == "smoke" else "support.agent_tasks_offline"
        command = [sys.executable, "-m", module, "pipeline", name, "--batch", "smoke", "--archive", str(root), "--json"]
        result = subprocess.run(command, capture_output=True, check=False)
        if result.returncode:
            raise SystemExit(f"{name} pipeline failed (exit {result.returncode}). Inspect the private archive.")
        try:
            summaries.append(verify_pipeline(root, json.loads(result.stdout), name, args.expected_head))
        except (KeyError, TypeError, OSError, json.JSONDecodeError):
            raise SystemExit(f"{name} rejected: invalid pipeline evidence") from None
        except ValueError as exc:
            raise SystemExit(f"{name} rejected: {exc}") from None
    print(json.dumps({"revision": args.expected_head, "scripted": summaries}, indent=2))


if __name__ == "__main__":
    main()
