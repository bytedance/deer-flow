#!/usr/bin/env python3
"""
Aggregate individual run results into benchmark summary statistics.

Reads grading.json files from run directories and produces:
- run_summary with mean, stddev, min, max for each metric
- delta between with_skill and without_skill configurations

Usage:
    python aggregate_benchmark.py <benchmark_dir>

Example:
    python aggregate_benchmark.py benchmarks/2026-01-15T10-30-00/

The script supports two directory layouts:

    Workspace layout (from skill-creator iterations):
    <benchmark_dir>/
    └── eval-N/
        ├── with_skill/
        │   ├── run-1/grading.json
        │   └── run-2/grading.json
        └── without_skill/
            ├── run-1/grading.json
            └── run-2/grading.json

    Legacy layout (with runs/ subdirectory):
    <benchmark_dir>/
    └── runs/
        └── eval-N/
            ├── with_skill/
            │   └── run-1/grading.json
            └── without_skill/
                └── run-1/grading.json
"""

import argparse
import json
import math
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

DELTA_METHOD = "equal_weight_per_shared_eval"


def calculate_stats(values: list[float]) -> dict:
    """Calculate mean, stddev, min, max for a list of values."""
    if not values:
        return {"mean": 0.0, "stddev": 0.0, "min": 0.0, "max": 0.0}

    n = len(values)
    mean = sum(values) / n

    if n > 1:
        variance = sum((x - mean) ** 2 for x in values) / (n - 1)
        stddev = math.sqrt(variance)
    else:
        stddev = 0.0

    return {
        "mean": round(mean, 4),
        "stddev": round(stddev, 4),
        "min": round(min(values), 4),
        "max": round(max(values), 4)
    }


def _read_timing_number(timing_data: dict, key: str, timing_file: Path) -> int | float | None:
    """Read an optional measurement without admitting invalid values to statistics."""
    value = timing_data.get(key)
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or value < 0
        or (isinstance(value, float) and not math.isfinite(value))
    ):
        print(f"Warning: ignoring invalid {key} in {timing_file}; expected a finite non-negative number", file=sys.stderr)
        return None
    return value


def _parse_prefixed_number(name: str, prefix: str) -> int | None:
    """Parse a strict ASCII numeric suffix from a prefixed directory name."""
    if not name.startswith(f"{prefix}-"):
        return None
    suffix = name[len(prefix) + 1:]
    if not (suffix and suffix.isascii() and suffix.isdigit()):
        return None
    return int(suffix)


def _list_prefixed_dirs(parent: Path, prefix: str) -> list[tuple[int, Path]]:
    """List numeric prefixed directories, canonical names first."""
    prefixed_dirs = []
    for entry in parent.glob(f"{prefix}-*"):
        if not entry.is_dir():
            continue
        number = _parse_prefixed_number(entry.name, prefix)
        if number is None:
            continue
        prefixed_dirs.append((number, entry))
    prefixed_dirs.sort(
        key=lambda item: (
            item[0],
            item[1].name != f"{prefix}-{item[0]}",
            item[1].name,
        )
    )
    return prefixed_dirs


def _read_explicit_eval_id(eval_dir: Path) -> int | None:
    """Read an explicit numeric eval_id from eval_metadata.json if present."""
    metadata_path = eval_dir / "eval_metadata.json"
    try:
        with open(metadata_path, encoding="utf-8") as mf:
            metadata = json.load(mf)
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return None
    if not isinstance(metadata, dict):
        return None
    raw_eval_id = metadata.get("eval_id")
    if isinstance(raw_eval_id, int) and not isinstance(raw_eval_id, bool):
        return raw_eval_id
    if isinstance(raw_eval_id, str) and raw_eval_id.isascii() and raw_eval_id.isdigit():
        return int(raw_eval_id)
    return None


def _list_eval_dirs(parent: Path) -> list[tuple[int, Path]]:
    """List eval directories by explicit eval_id or numeric name, canonical names first."""
    eval_dirs = []
    for entry in parent.glob("eval-*"):
        if not entry.is_dir():
            continue
        dir_eval_id = _parse_prefixed_number(entry.name, "eval")
        explicit_eval_id = _read_explicit_eval_id(entry)
        eval_id = explicit_eval_id if explicit_eval_id is not None else dir_eval_id
        if eval_id is None:
            continue
        eval_dirs.append((eval_id, entry))
    eval_dirs.sort(
        key=lambda item: (
            item[0],
            item[1].name != f"eval-{item[0]}",
            item[1].name,
        )
    )
    return eval_dirs


def load_run_results(benchmark_dir: Path, *, skipped_runs: Counter | None = None) -> dict:
    """
    Load all run results from a benchmark directory.

    Returns dict keyed by config name (e.g. "with_skill"/"without_skill",
    or "new_skill"/"old_skill"), each containing a list of run results.
    """
    if skipped_runs is None:
        skipped_runs = Counter()

    # Support both layouts: eval dirs directly under benchmark_dir, or under runs/
    runs_dir = benchmark_dir / "runs"
    runs_eval_dirs = _list_eval_dirs(runs_dir) if runs_dir.is_dir() else []
    if runs_eval_dirs:
        eval_dirs = runs_eval_dirs
    else:
        eval_dirs = _list_eval_dirs(benchmark_dir)
    if not eval_dirs:
        print(f"No eval directories found in {benchmark_dir} or {benchmark_dir / 'runs'}", file=sys.stderr)
        return {}

    results: dict[str, list] = {}
    has_flat_runs = False
    seen_eval_dirs: dict[int, Path] = {}

    for eval_id, eval_dir in eval_dirs:
        if eval_id in seen_eval_dirs:
            print(
                f"Warning: skipping {eval_dir} because eval_id {eval_id} is already loaded from {seen_eval_dirs[eval_id]}",
                file=sys.stderr,
            )
            continue

        eval_results: dict[str, list] = {}
        eval_loaded = False
        eval_has_flat_runs = False

        # Discover config directories dynamically rather than hardcoding names
        for config_dir in sorted(eval_dir.iterdir()):
            if not config_dir.is_dir():
                continue
            run_dirs = _list_prefixed_dirs(config_dir, "run")
            is_flat = not run_dirs and (config_dir / "grading.json").is_file()
            if is_flat:
                # Flat layout (eval-<ID>/<config>/{outputs/,grading.json}) as
                # documented in SKILL.md and grader.md: the config dir is the run.
                run_dirs = [(1, config_dir)]
            # Skip non-config directories (inputs, outputs, etc.)
            if not run_dirs:
                continue
            config = config_dir.name
            if not is_flat:
                eval_results.setdefault(config, [])

            seen_run_dirs: dict[int, Path] = {}
            for run_number, run_dir in run_dirs:
                if run_number in seen_run_dirs:
                    print(
                        f"Warning: skipping {run_dir} because run_number {run_number} is already loaded from {seen_run_dirs[run_number]}",
                        file=sys.stderr,
                    )
                    continue
                grading_file = run_dir / "grading.json"

                if not grading_file.exists():
                    print(f"Warning: grading.json not found in {run_dir}", file=sys.stderr)
                    skipped_runs[config] += 1
                    continue

                try:
                    with open(grading_file, encoding="utf-8") as f:
                        grading = json.load(f)
                except json.JSONDecodeError as e:
                    print(f"Warning: Invalid JSON in {grading_file}: {e}", file=sys.stderr)
                    skipped_runs[config] += 1
                    continue

                summary = grading.get("summary", {}) if isinstance(grading, dict) else {}
                pass_rate = summary.get("pass_rate") if isinstance(summary, dict) else None
                if type(pass_rate) not in (int, float) or not 0 <= pass_rate <= 1:
                    print(f"Warning: Missing or invalid grading summary in {grading_file}", file=sys.stderr)
                    skipped_runs[config] += 1
                    continue

                # Extract metrics
                result = {
                    "eval_id": eval_id,
                    "run_number": run_number,
                    "pass_rate": pass_rate,
                    "passed": summary.get("passed", 0),
                    "failed": summary.get("failed", 0),
                    "total": summary.get("total", 0),
                }

                # Read recorded tokens independently of the grading duration.
                timing = grading.get("timing", {})
                result["time_seconds"] = timing.get("total_duration_seconds", 0.0)
                timing_file = run_dir / "timing.json"
                try:
                    if timing_file.exists():
                        with open(timing_file, encoding="utf-8") as tf:
                            timing_data = json.load(tf)
                        if not isinstance(timing_data, dict):
                            print(f"Warning: ignoring non-object timing data in {timing_file}", file=sys.stderr)
                            timing_data = {}
                        duration = _read_timing_number(timing_data, "total_duration_seconds", timing_file)
                        if result["time_seconds"] == 0.0:
                            result["time_seconds"] = duration if duration is not None else 0.0
                        result["tokens"] = _read_timing_number(timing_data, "total_tokens", timing_file)
                except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
                    print(f"Warning: Unable to read timing data in {timing_file}: {e}", file=sys.stderr)

                # Extract metrics if available
                metrics = grading.get("execution_metrics", {})
                result["tool_calls"] = metrics.get("total_tool_calls", 0)
                # Keep the legacy proxy only when no token count was recorded.
                if result.get("tokens") is None:
                    result["tokens"] = metrics.get("output_chars", 0)
                result["errors"] = metrics.get("errors_encountered", 0)

                # Extract expectations — viewer requires fields: text, passed, evidence
                raw_expectations = grading.get("expectations", [])
                for exp in raw_expectations:
                    if "text" not in exp or "passed" not in exp:
                        print(f"Warning: expectation in {grading_file} missing required fields (text, passed, evidence): {exp}", file=sys.stderr)
                result["expectations"] = raw_expectations

                # Extract notes from user_notes_summary
                notes_summary = grading.get("user_notes_summary", {})
                notes = []
                notes.extend(notes_summary.get("uncertainties", []))
                notes.extend(notes_summary.get("needs_review", []))
                notes.extend(notes_summary.get("workarounds", []))
                result["notes"] = notes

                eval_results.setdefault(config, []).append(result)
                seen_run_dirs[run_number] = run_dir
                eval_loaded = True
                if is_flat:
                    eval_has_flat_runs = True

        if not eval_loaded:
            continue
        for config, runs in eval_results.items():
            results.setdefault(config, []).extend(runs)
        has_flat_runs = has_flat_runs or eval_has_flat_runs
        seen_eval_dirs[eval_id] = eval_dir

    if has_flat_runs and "with_skill" in results:
        return dict(sorted(results.items(), key=lambda item: item[0] != "with_skill"))
    return results


def shared_eval_ids(results: dict) -> set:
    """Eval IDs with accepted runs in both of the compared (first two) configs."""
    compared = list(results.values())[:2]
    if len(compared) < 2:
        return set()
    return {r["eval_id"] for r in compared[0]} & {r["eval_id"] for r in compared[1]}


def aggregate_results(results: dict) -> dict:
    """
    Aggregate run results into summary statistics.

    Returns run_summary with stats for each configuration and delta.
    """
    run_summary = {}
    configs = list(results.keys())

    for config in configs:
        runs = results.get(config, [])

        if not runs:
            run_summary[config] = {
                "pass_rate": {"mean": 0.0, "stddev": 0.0, "min": 0.0, "max": 0.0},
                "time_seconds": {"mean": 0.0, "stddev": 0.0, "min": 0.0, "max": 0.0},
                "tokens": {"mean": 0, "stddev": 0, "min": 0, "max": 0}
            }
            continue

        pass_rates = [r["pass_rate"] for r in runs]
        times = [r["time_seconds"] for r in runs]
        token_counts = [r.get("tokens", 0) for r in runs]

        run_summary[config] = {
            "pass_rate": calculate_stats(pass_rates),
            "time_seconds": calculate_stats(times),
            "tokens": calculate_stats(token_counts)
        }

    # Calculate delta between the first two configs, using only the evals both
    # of them measured: different prompts are not a comparison. Each eval counts
    # once per side, so uneven repeat counts do not change its weight.
    shared = shared_eval_ids(results)
    if not shared:
        run_summary["delta"] = {}
        return run_summary

    def shared_mean(config: str, key: str) -> float:
        by_eval = {}
        for r in results[config]:
            if r["eval_id"] in shared:
                by_eval.setdefault(r["eval_id"], []).append(r.get(key, 0))
        eval_means = [sum(by_eval[e]) / len(by_eval[e]) for e in sorted(by_eval)]
        return sum(eval_means) / len(eval_means)

    delta_pass_rate = shared_mean(configs[0], "pass_rate") - shared_mean(configs[1], "pass_rate")
    delta_time = shared_mean(configs[0], "time_seconds") - shared_mean(configs[1], "time_seconds")
    delta_tokens = shared_mean(configs[0], "tokens") - shared_mean(configs[1], "tokens")

    run_summary["delta"] = {
        "pass_rate": f"{delta_pass_rate:+.2f}",
        "time_seconds": f"{delta_time:+.1f}",
        "tokens": f"{delta_tokens:+.0f}"
    }

    return run_summary


def generate_benchmark(benchmark_dir: Path, skill_name: str = "", skill_path: str = "") -> dict:
    """
    Generate complete benchmark.json from run results.
    """
    skipped_runs = Counter()
    results = load_run_results(benchmark_dir, skipped_runs=skipped_runs)
    run_summary = aggregate_results(results)

    # Build runs array for benchmark.json
    runs = []
    for config in results:
        for result in results[config]:
            runs.append({
                "eval_id": result["eval_id"],
                "configuration": config,
                "run_number": result["run_number"],
                "result": {
                    "pass_rate": result["pass_rate"],
                    "passed": result["passed"],
                    "failed": result["failed"],
                    "total": result["total"],
                    "time_seconds": result["time_seconds"],
                    "tokens": result.get("tokens", 0),
                    "tool_calls": result.get("tool_calls", 0),
                    "errors": result.get("errors", 0)
                },
                "expectations": result["expectations"],
                "notes": result["notes"]
            })

    eval_ids = sorted({run["eval_id"] for run in runs})
    run_counts = Counter((run["eval_id"], run["configuration"]) for run in runs)
    counts_by_eval = {
        eval_id: {config: run_counts[eval_id, config] for config in results}
        for eval_id in eval_ids
    }
    observed_counts = {count for counts in counts_by_eval.values() for count in counts.values()}
    uniform_count = next(iter(observed_counts)) if len(observed_counts) == 1 else None

    # Record which evals the delta covers when it leaves some of them out
    shared = shared_eval_ids(results)
    delta_eval_ids = sorted(shared) if shared and len(shared) < len(eval_ids) else None

    benchmark = {
        "metadata": {
            "skill_name": skill_name or "<skill-name>",
            "skill_path": skill_path or "<path/to/skill>",
            "executor_model": "<model-name>",
            "analyzer_model": "<model-name>",
            "timestamp": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "evals_run": eval_ids,
            "runs_per_configuration": uniform_count,
            **({"skipped_runs_by_configuration": dict(skipped_runs)} if skipped_runs else {}),
            "delta_method": DELTA_METHOD,
            **({"run_counts_by_eval": counts_by_eval} if len(observed_counts) > 1 else {}),
            **({"delta_eval_ids": delta_eval_ids} if delta_eval_ids else {}),
        },
        "runs": runs,
        "run_summary": run_summary,
        "notes": []  # To be filled by analyzer
    }

    return benchmark


def generate_markdown(benchmark: dict) -> str:
    """Generate human-readable benchmark.md from benchmark data."""
    metadata = benchmark["metadata"]
    run_summary = benchmark["run_summary"]
    delta_label = (
        "Delta (equal weight per shared eval)"
        if metadata.get("delta_method") == DELTA_METHOD
        else "Delta"
    )

    # Determine config names (excluding "delta")
    configs = [k for k in run_summary if k != "delta"]
    config_a = configs[0] if len(configs) >= 1 else "config_a"
    config_b = configs[1] if len(configs) >= 2 else "config_b"
    label_a = config_a.replace("_", " ").title()
    label_b = config_b.replace("_", " ").title()

    evals = ", ".join(map(str, metadata["evals_run"]))
    uniform_count = metadata["runs_per_configuration"]
    if uniform_count is not None:
        run_label = "run" if uniform_count == 1 else "runs"
        evals += f" ({uniform_count} {run_label} each per configuration)"
    else:
        counts_by_eval = metadata.get("run_counts_by_eval", {})
        for eval_id, counts in counts_by_eval.items():
            breakdown = ", ".join(f"{config}={count}" for config, count in counts.items())
            evals += f"\n- Eval {eval_id}: {breakdown}"

    skipped = metadata.get("skipped_runs_by_configuration")
    if skipped:
        breakdown = ", ".join(f"{config}={count}" for config, count in skipped.items())
        evals += f"\n\n**Skipped runs**: {breakdown}. Only accepted runs contribute to the results."

    lines = [
        f"# Skill Benchmark: {metadata['skill_name']}",
        "",
        f"**Model**: {metadata['executor_model']}",
        f"**Date**: {metadata['timestamp']}",
        f"**Evals**: {evals}",
        "",
        "## Summary",
        "",
        f"| Metric | {label_a} | {label_b} | {delta_label} |",
        "|--------|------------|---------------|-------|",
    ]

    a_summary = run_summary.get(config_a, {})
    b_summary = run_summary.get(config_b, {})
    delta = run_summary.get("delta", {})

    # Format pass rate
    a_pr = a_summary.get("pass_rate", {})
    b_pr = b_summary.get("pass_rate", {})
    lines.append(f"| Pass Rate | {a_pr.get('mean', 0)*100:.0f}% ± {a_pr.get('stddev', 0)*100:.0f}% | {b_pr.get('mean', 0)*100:.0f}% ± {b_pr.get('stddev', 0)*100:.0f}% | {delta.get('pass_rate', '—')} |")

    # Format time
    a_time = a_summary.get("time_seconds", {})
    b_time = b_summary.get("time_seconds", {})
    lines.append(f"| Time | {a_time.get('mean', 0):.1f}s ± {a_time.get('stddev', 0):.1f}s | {b_time.get('mean', 0):.1f}s ± {b_time.get('stddev', 0):.1f}s | {delta['time_seconds'] + 's' if 'time_seconds' in delta else '—'} |")

    # Format tokens
    a_tokens = a_summary.get("tokens", {})
    b_tokens = b_summary.get("tokens", {})
    lines.append(f"| Tokens | {a_tokens.get('mean', 0):.0f} ± {a_tokens.get('stddev', 0):.0f} | {b_tokens.get('mean', 0):.0f} ± {b_tokens.get('stddev', 0):.0f} | {delta.get('tokens', '—')} |")

    if metadata.get("delta_eval_ids"):
        covered = ", ".join(map(str, metadata["delta_eval_ids"]))
        lines.extend(["", f"Delta covers only the evals measured in both configurations: {covered}."])

    if not delta:
        # Show an unmeasured side as missing rather than as a zero score
        measured = {run["configuration"] for run in benchmark["runs"]}
        for index in range(len(lines) - 3, len(lines)):
            cells = lines[index].split("|")
            for column, config in ((2, config_a), (3, config_b)):
                if config not in measured:
                    cells[column] = " — "
            lines[index] = "|".join(cells)
        lines.extend(["", "Comparison incomplete: delta omitted until both configurations have accepted runs for the same eval."])

    # Notes section
    if benchmark.get("notes"):
        lines.extend([
            "",
            "## Notes",
            ""
        ])
        for note in benchmark["notes"]:
            lines.append(f"- {note}")

    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(
        description="Aggregate benchmark run results into summary statistics"
    )
    parser.add_argument(
        "benchmark_dir",
        type=Path,
        help="Path to the benchmark directory"
    )
    parser.add_argument(
        "--skill-name",
        default="",
        help="Name of the skill being benchmarked"
    )
    parser.add_argument(
        "--skill-path",
        default="",
        help="Path to the skill being benchmarked"
    )
    parser.add_argument(
        "--output", "-o",
        type=Path,
        help="Output path for benchmark.json (default: <benchmark_dir>/benchmark.json)"
    )

    args = parser.parse_args()

    if not args.benchmark_dir.exists():
        print(f"Directory not found: {args.benchmark_dir}", file=sys.stderr)
        sys.exit(1)

    # Generate benchmark
    benchmark = generate_benchmark(args.benchmark_dir, args.skill_name, args.skill_path)

    # Refuse to write an all-zero benchmark when no run results were loaded
    if not benchmark["runs"]:
        print(f"No run results found in {args.benchmark_dir}; nothing to aggregate", file=sys.stderr)
        sys.exit(1)

    # Determine output paths
    output_json = args.output or (args.benchmark_dir / "benchmark.json")
    output_md = output_json.with_suffix(".md")

    # Write benchmark.json
    with open(output_json, "w", encoding="utf-8") as f:
        json.dump(benchmark, f, indent=2)
    print(f"Generated: {output_json}")

    # Write benchmark.md
    markdown = generate_markdown(benchmark)
    with open(output_md, "w", encoding="utf-8") as f:
        f.write(markdown)
    print(f"Generated: {output_md}")

    # Print summary
    run_summary = benchmark["run_summary"]
    configs = [k for k in run_summary if k != "delta"]
    delta = run_summary.get("delta", {})

    print("\nSummary:")
    measured = {run["configuration"] for run in benchmark["runs"]}
    for config in configs:
        label = config.replace("_", " ").title()
        if config not in measured:
            print(f"  {label}: —")
            continue
        pr = run_summary[config]["pass_rate"]["mean"]
        print(f"  {label}: {pr*100:.1f}% pass rate")
    print(f"  Delta:         {delta.get('pass_rate', '—')}")


if __name__ == "__main__":
    main()
