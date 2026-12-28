"""Print a normalized report for a local benchmark JSON file."""

import argparse
import json
import sys
from pathlib import Path
from typing import Never

from . import read_report


class _ReportParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        # Reserve exit 2 for missing evidence and keep input paths out of stderr.
        self.print_usage(sys.stderr)
        self.exit(3, "expected one report file\n")


def main() -> int:
    """Write one JSON object, or a diagnostic without the original payload."""
    parser = _ReportParser(prog="python -m scripts.benchmark.offline_report", description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        result = read_report(args.report)
    except OSError:
        print("cannot read report", file=sys.stderr)
        return 3
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 3
    print(json.dumps(result, sort_keys=True))
    return {"PASS": 0, "FAIL": 1, "MISSING_EVIDENCE": 2}[result["verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())
