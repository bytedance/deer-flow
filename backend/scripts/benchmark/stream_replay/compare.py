"""Run the same replay benchmark in two backend checkouts in ABBA order."""

import argparse
import json
import os
import statistics
import subprocess
from pathlib import Path


def summarize(first: dict, second: dict, third: dict, last: dict) -> dict:
    case = {key: first[key] for key in ("redis_version", "events", "head_bytes", "subscribers", "rounds")}
    for result in (second, third, last):
        if any(result[key] != value for key, value in case.items()):
            raise ValueError("Replay inputs or Redis version changed between runs")
    if first["revision"] == second["revision"]:
        raise ValueError("Use two different checkout revisions")

    def combine(a: dict, b: dict) -> dict:
        if a["revision"] != b["revision"]:
            raise ValueError("Checkout revision changed between runs")
        samples = a["samples_ms"] + b["samples_ms"]
        metrics = {"revision": a["revision"], "median_ms": statistics.median(samples), "samples_ms": samples}
        for field in ("redis_input_bytes_per_round", "redis_output_bytes_per_round"):
            values = (a[field], b[field])
            metrics[field] = None if None in values else statistics.mean(values)
        return metrics

    return {**case, "rounds": 2 * case["rounds"], "baseline": combine(first, last), "candidate": combine(second, third)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True, help="Baseline checkout's backend directory")
    args, options = parser.parse_known_args()
    script = Path(__file__).resolve().with_name("bench_redis.py")
    command = ["uv", "run", "--locked", "--extra", "redis", "python", str(script), *options]
    env = os.environ.copy()
    env.pop("VIRTUAL_ENV", None)
    env.pop("PYTHONPATH", None)

    def run(directory: Path) -> dict:
        return json.loads(subprocess.check_output(command, cwd=directory, env=env, text=True))

    candidate = script.parents[3]
    print(json.dumps(summarize(run(args.baseline), run(candidate), run(candidate), run(args.baseline))))


if __name__ == "__main__":
    main()
