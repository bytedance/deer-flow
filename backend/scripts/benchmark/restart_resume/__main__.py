"""Emit a JSON report; use a nonzero exit status for any failed check."""

import json

from . import run_case

if __name__ == "__main__":
    report = run_case()
    print(json.dumps(report, sort_keys=True, indent=2))
    raise SystemExit(0 if report["passed"] else 1)
