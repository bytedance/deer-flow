"""Run the offline artifact case from a DeerFlow backend checkout."""

import argparse
import json
from pathlib import Path

from . import run_case


def main() -> int:
    parser = argparse.ArgumentParser(description="Check a multi-step artifact revision without a model provider.")
    parser.add_argument("--output", type=Path, help="Write the JSON report here instead of stdout.")
    args = parser.parse_args()
    report = run_case()
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
