"""Run the same replay benchmark in two backend checkouts in ABBA order."""

import argparse
import json
import os
import statistics
import subprocess
from pathlib import Path


def summarize(base_first: dict, candidate_first: dict, candidate_last: dict, base_last: dict) -> dict:
    """Pool samples by revision, preserving both runs' contribution to tail latency."""
    case = {key: base_first[key] for key in ("redis_version", "events", "head_bytes", "subscribers", "rounds")}
    for result in (base_first, candidate_first, candidate_last, base_last):
        if len(result["samples_ms"]) != case["rounds"]:
            raise ValueError("Incomplete replay samples")
        if any(result[key] != value for key, value in case.items()):
            raise ValueError("Replay inputs or Redis version changed between runs")
    if base_first["revision"] == candidate_first["revision"]:
        raise ValueError("Use two different checkout revisions")

    def combine(first: dict, last: dict) -> dict:
        if first["revision"] != last["revision"]:
            raise ValueError("Checkout revision changed between runs")
        samples = first["samples_ms"] + last["samples_ms"]
        percentiles = statistics.quantiles(samples, n=100, method="inclusive")
        metrics = {
            "revision": first["revision"],
            "median_ms": statistics.median(samples),
            "p95_ms": percentiles[94],
            "p99_ms": percentiles[98],
            "replays_per_second": case["subscribers"] * len(samples) * 1000 / sum(samples),
            "samples_ms": samples,
        }
        for field in ("redis_input_bytes_per_round", "redis_output_bytes_per_round", "redis_main_cpu_ms_per_round"):
            values = (first[field], last[field])
            metrics[field] = None if None in values else statistics.mean(values)
        return metrics

    return {**case, "rounds": 2 * case["rounds"], "baseline": combine(base_first, base_last), "candidate": combine(candidate_first, candidate_last)}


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
