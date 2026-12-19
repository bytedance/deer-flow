"""Run from backend with python -m scripts.benchmark.denied_tool_call."""

import json

from . import run_case

if __name__ == "__main__":
    report = run_case()
    print(json.dumps(report, indent=2, sort_keys=True))
    raise SystemExit(0 if report["passed"] else 1)
