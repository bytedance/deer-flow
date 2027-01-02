"""Run from backend with python -m scripts.benchmark.long_horizon_stop."""

import json
import subprocess
from pathlib import Path

from . import run_matrix


def main() -> None:
    report = run_matrix()
    try:
        revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        report["source_revision"] = None
    else:
        report["source_revision"] = revision.stdout.strip()
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
