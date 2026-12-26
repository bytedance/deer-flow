"""Compare DeerFlow's first search query with human queries for each backstory.

Evaluation only. Prepare the dataset first with prepare.py; this script loads
the newest runs/<dd-mm-yy>/dataset/ CSV by default.

The Gateway comes from gateway.py: hosted in this process by default, or an
already running one with --url. This file only evaluates.
"""

import argparse
import csv
import hashlib
import io
import json
import os
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from statistics import fmean

import httpx

from deerflow.config.extensions_config import ExtensionsConfig

if __package__:
    from .gateway import local_gateway, remote_gateway
    from .metrics import lexical, semantic
else:  # python scripts/benchmark/search_query/run.py
    from gateway import local_gateway, remote_gateway
    from metrics import lexical, semantic

HERE = Path(__file__).resolve().parent
RUNS_DIR = HERE / "runs"
REPO_ROOT = HERE.parents[3]
DATASET_NAME = "uqv100_evaluation_dataset.csv"
DEFAULT_CONFIG = REPO_ROOT / "config.yaml"
COLUMNS = ("UQV100Id", "Backstory", "Top 5 SpelledNormQueries")
CONTEXT = {"subagent_enabled": False}


@dataclass
class Case:
    case_id: str
    backstory: str
    references: list[str]


def latest_dataset(runs_dir: Path | None = None) -> Path:
    """Return the CSV in the most recent runs/<dd-mm-yy>/dataset/ folder."""
    runs_dir = runs_dir or RUNS_DIR
    found = []
    for folder in runs_dir.iterdir() if runs_dir.is_dir() else []:
        try:
            day = datetime.strptime(folder.name, "%d-%m-%y").date()
        except ValueError:
            continue
        candidate = folder / "dataset" / DATASET_NAME
        if candidate.is_file():
            found.append((day, candidate))
    if not found:
        raise FileNotFoundError(f"No prepared dataset found under {runs_dir}. Run prepare.py first")
    return max(found)[1]


def parse_cases(data: bytes) -> list[Case]:
    """Parse the prepared CSV from bytes the caller already read, so the same snapshot can be hashed."""
    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""))
    if not set(COLUMNS).issubset(reader.fieldnames or []):
        raise ValueError(f"Expected CSV columns {COLUMNS}")
    cases = []
    seen = set()
    for row in reader:
        case_id, backstory, raw_queries = (row[key] or "" for key in COLUMNS)
        case_id = case_id.strip()
        references = [query.strip() for query in raw_queries.split("|") if query.strip()]
        if not case_id or case_id in seen or not backstory.strip() or not references or None in row:
            raise ValueError(f"Invalid or duplicate case at CSV line {reader.line_num}")
        seen.add(case_id)
        cases.append(Case(case_id, backstory, references))
    if not cases:
        raise ValueError("Dataset contains no cases")
    return cases


@dataclass
class Result:
    case_id: str
    reference_count: int
    outcome: str = "error"
    generated_query: str | None = None
    semantic_mean: float | None = None
    lexical_jaccard_mean: float | None = None
    thread_id: str | None = None
    decisions: int = 0
    model: str | None = None
    error: str | None = None


class DecisionError(ValueError):
    """A safe diagnostic about the checkpoint, excluding provider payloads."""


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def runtime_artifacts(specifications: list[str]) -> dict:
    """Identify operator-retained deployment snapshots without copying secrets."""
    artifacts = {}
    for specification in specifications:
        name, separator, filename = specification.partition("=")
        if not separator or not name or not filename or name in artifacts:
            raise ValueError("Runtime artifacts must have unique NAME=PATH entries")
        artifacts[name] = {"sha256": hashlib.sha256(Path(filename).read_bytes()).hexdigest()}
    return artifacts


def record_runtime(client: httpx.Client, row: Result, state: dict, records: list[dict]) -> None:
    """Read host-produced evidence, never arbitrary run kwargs/provider payloads."""
    runs = client.get(f"threads/{row.thread_id}/runs").raise_for_status().json()
    previous = {record["run_id"] for record in records}
    current = [run for run in runs if run["run_id"] not in previous]
    if len(current) != 1:
        raise DecisionError("Cannot associate checkpoint with exactly one Gateway run")
    run = current[0]
    record = {"run_id": run["run_id"], "checkpoint_sha256": fingerprint(state)}
    records.append(record)
    proof = run.get("metadata", {}).get("deerflow_assembly_evidence")
    if not isinstance(proof, dict) or proof.get("source") != "host_assembly" or proof.get("schema_version") != 1:
        raise DecisionError("Gateway did not provide supported assembly evidence")
    if proof.get("thread_id") != row.thread_id or proof.get("run_id") != run["run_id"]:
        raise DecisionError("Gateway assembly evidence belongs to another run")
    # The public contract already excludes prompts, headers, URLs and credentials.
    keys = ("schema_version", "source", "thread_id", "run_id", "agent", "model", "parameters", "model_version", "instructions_version", "tools_version", "skills_version", "policy_version", "version")
    if any(key not in proof for key in keys):
        raise DecisionError("Gateway assembly evidence is incomplete")
    row.model = proof["model"]
    record.update(
        {
            "assembly": {key: proof[key] for key in keys},
            "context_messages": [{"type": message["type"], "content": message.get("content")} for message in state.get("messages", []) if message.get("type") in ("human", "system")],
        }
    )


def evaluate(case: Case, client: httpx.Client, model: str | None, encoder, *, max_decisions: int = 8, runtime: list[dict] | None = None) -> Result:
    row = Result(case.case_id, len(case.references))
    records = runtime if runtime is not None else []
    try:
        row.thread_id = client.post("threads", json={}).raise_for_status().json()["thread_id"]
        payload = {
            "input": {"messages": [{"role": "user", "content": case.backstory}]},
            # Resuming this breakpoint executes the pending preparatory batch,
            # then stops before the next tools batch. Never resume a search batch.
            "interrupt_before": ["tools"],
            "context": {**CONTEXT, **({"model_name": model} if model else {})},
        }
        for decision in range(1, max_decisions + 1):
            state = client.post(f"threads/{row.thread_id}/runs/wait", json=payload).raise_for_status().json()
            row.decisions = decision
            if not isinstance(state, dict) or state.get("status") == "error":
                raise DecisionError("Gateway run failed; inspect Gateway logs")
            record_runtime(client, row, state, records)
            messages = state.get("messages")
            if not isinstance(messages, list) or not messages or messages[-1].get("type") != "ai":
                raise DecisionError("Gateway did not return an assistant decision; check pending approvals")
            message = messages[-1]
            calls = message.get("tool_calls", [])
            invalid = message.get("invalid_tool_calls", [])
            if invalid:
                raise DecisionError("Cannot identify first search query in malformed tool batch")
            search = next((call for call in calls if call["name"] == "web_search"), None)
            if search is not None:
                break
            if not calls:
                if not message.get("content"):
                    raise DecisionError("Empty assistant response")
                row.outcome = "direct_answer"
                return row
            payload["input"] = None
        else:
            row.outcome = "decision_limit"
            return row
        query = search["args"].get("query")
        if not isinstance(query, str) or not query.strip():
            raise DecisionError("First web_search call has no usable query")
        row.generated_query = query
        row.semantic_mean = fmean(semantic.similarities(query, case.references, encoder))
        row.lexical_jaccard_mean = fmean(lexical.similarity(query, ref) for ref in case.references)
        row.outcome = "scored"
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise PermissionError("Gateway denied access. Check DEERFLOW_BENCHMARK_TOKEN and its threads:write, runs:create and runs:read scopes.") from exc
        row.error = f"Gateway HTTP {exc.response.status_code}"
    except DecisionError as exc:
        row.error = str(exc)
    except (httpx.RequestError, KeyError, TypeError, AttributeError, RuntimeError, ValueError) as exc:
        # Keep provider payloads and credentials out of results.
        row.error = type(exc).__name__
    return row


def run(cases, client, model, encoder, output: Path, provenance: dict, *, max_decisions: int = 8) -> dict:
    if max_decisions < 1:
        raise ValueError("max_decisions must be positive")
    output.mkdir(parents=True, exist_ok=True)
    if (output / "results.csv").exists():
        raise ValueError(f"Output directory already holds results: {output}")
    (output / ".gitignore").write_text("*\n", encoding="utf-8")
    counts = Counter()
    scored: list[Result] = []
    configuration = {
        "schema_version": 1,
        "case_ids": [case.case_id for case in cases],
        "max_decisions": max_decisions,
        "interrupt_before": ["tools"],
        "context": CONTEXT,
        "client_timeout_seconds": 180,
        "client_retries": 0,
        "model_selection": model,
        "provenance": provenance,
    }
    (output / "configuration.json").write_text(json.dumps(configuration, indent=2) + "\n", encoding="utf-8")
    with (output / "results.csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=[f.name for f in fields(Result)] + ["backstory", "human_queries"])
        writer.writeheader()
        for index, case in enumerate(cases):
            runtime = []
            row = evaluate(case, client, model, encoder, max_decisions=max_decisions, runtime=runtime)
            # IDs can originate in caller-supplied datasets; never use them as paths.
            (output / f"runtime-{index:04d}.json").write_text(json.dumps({"case_id": case.case_id, "thread_id": row.thread_id, "runs": runtime}, indent=2) + "\n", encoding="utf-8")
            writer.writerow({**asdict(row), "backstory": case.backstory, "human_queries": json.dumps(case.references, ensure_ascii=False)})
            file.flush()
            counts[row.outcome] += 1
            if row.outcome == "scored":
                scored.append(row)
            # Live progress, so a long run shows what it is doing.
            score = f"semantic {row.semantic_mean:.3f}  lexical {row.lexical_jaccard_mean:.3f}" if row.outcome == "scored" else row.error or ""
            print(f"[{index + 1}/{len(cases)}] {case.case_id}: {row.outcome}  {score}  {row.generated_query or ''}", flush=True)
    summary = {
        "backstories": len(cases),
        "outcomes": {key: counts[key] for key in ("scored", "direct_answer", "decision_limit", "error")},
        "coverage": counts["scored"] / len(cases),
        # Means over scored backstories only; unscored outcomes are never zeros.
        "scored_means": {metric: fmean(getattr(row, metric) for row in scored) if scored else None for metric in ("semantic_mean", "lexical_jaccard_mean")},
        "provenance": provenance,
    }
    # The caller writes summary.json only after its drift checks accept the run.
    return summary


def default_artifacts(config: Path | None, extra: list[str]) -> dict:
    if config is None:
        # A remote Gateway loads its own files; local ones would misdescribe it, so only
        # operator-supplied --runtime-artifact snapshots identify that deployment.
        return runtime_artifacts(extra)
    # The in-process Gateway resolves extensions with this process's environment and
    # working directory, so fingerprint the same file it loads (env override included).
    extensions = ExtensionsConfig.resolve_config_path()
    defaults = {"config": config, **({"extensions_config": extensions} if extensions else {})}
    return runtime_artifacts([f"{name}={path}" for name, path in defaults.items() if Path(path).is_file()] + extra)


def run_directory(now: datetime, name: str | None = None, runs_dir: Path | None = None) -> Path:
    """Group runs by local day, next to that day's dataset/: runs/<dd-mm-yy>/run-<HH-MM-SS>[-<name>]/."""
    if name is not None and (not name.strip() or Path(name).name != name or name in (".", "..")):
        raise ValueError("--name must be a plain folder name")
    folder = f"run-{now:%H-%M-%S}" + (f"-{name}" if name else "")
    return (runs_dir or RUNS_DIR) / now.strftime("%d-%m-%y") / folder


def git(*args: str, cwd: Path = HERE) -> str | None:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    return result.stdout.strip() or None


def uncommitted_sha256(cwd: Path = HERE) -> str | None:
    """Hash edits to tracked files plus the content of untracked, non-ignored files.

    ``git diff HEAD`` alone misses new files, yet a new module, prompt or skill
    changes what the Gateway runs.
    """
    diff = git("diff", "HEAD", cwd=cwd)
    # ":/" lists the whole repository; paths come back relative to cwd.
    untracked = sorted(filter(None, (git("ls-files", "--others", "--exclude-standard", "-z", "--", ":/", cwd=cwd) or "").split("\0")))
    if not diff and not untracked:
        return None
    digest = hashlib.sha256((diff or "").encode())
    for name in untracked:
        path = cwd / name
        # Only regular files are read. A symlink is hashed by its stored target text:
        # following it would raise on a directory target or a dangling link. Any other
        # entry (a nested repository listed as "dir/", a pipe, a socket) is recorded by
        # name only, because reading it would raise or block. The entry kind is hashed
        # too, so a link and a file with the same bytes give different fingerprints.
        if path.is_symlink():
            kind, content = b"symlink", os.readlink(path).encode()
        elif path.is_file():
            kind, content = b"file", path.read_bytes()
        else:
            kind, content = b"other", b""
        digest.update(b"\0" + name.encode() + b"\0" + kind + b"\0" + hashlib.sha256(content).digest())
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate DeerFlow's first web_search query against human queries.")
    parser.add_argument("--name", help="Optional label appended to the run folder: runs/<dd-mm-yy>/run-<HH-MM-SS>-<name>/")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="config.yaml for the in-process Gateway (default: the repository config.yaml)")
    parser.add_argument("--url", default=os.getenv("DEERFLOW_BENCHMARK_URL"), help="Use an already running Gateway at this URL instead, e.g. http://127.0.0.1:8001/api (token: DEERFLOW_BENCHMARK_TOKEN)")
    parser.add_argument("--dataset", type=Path, help="Prepared CSV (default: newest runs/<dd-mm-yy>/dataset/ CSV made by prepare.py)")
    parser.add_argument("--limit", type=int, help="Evaluate only the first N backstories in CSV order")
    parser.add_argument("--model", help="DeerFlow model name (default: Gateway configuration)")
    parser.add_argument("--max-decisions", type=int, default=8, help="Maximum assistant checkpoints inspected per backstory")
    parser.add_argument("--gateway-revision", help="Revision of the deployed Gateway; required with --url (default for the in-process Gateway: git rev-parse HEAD of this checkout)")
    parser.add_argument("--runtime-artifact", action="append", default=[], metavar="NAME=PATH", help="Extra file to fingerprint (hashes only, never contents)")
    parser.add_argument("--output-dir", type=Path, help="New directory for the results (overrides --name)")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.max_decisions < 1:
        parser.error("--max-decisions must be positive")
    if args.gateway_revision is not None and not args.gateway_revision.strip():
        parser.error("--gateway-revision must not be blank")
    config = None if args.url else args.config
    if config is not None and not config.is_file():
        parser.error(f"Config not found: {config}. Run `make config` at the repository root, or pass --config")
    if args.url and not args.gateway_revision:
        # The runner checkout says nothing about what a remote Gateway deployed.
        parser.error("--gateway-revision is required with --url")
    git_revision = git("rev-parse", "HEAD")
    if args.gateway_revision:
        gateway_revision = {"value": args.gateway_revision, "source": "operator"}
    elif git_revision:
        gateway_revision = {"value": git_revision, "source": "git_rev_parse_head"}
    else:
        parser.error("git rev-parse HEAD failed; pass --gateway-revision")
    artifacts = default_artifacts(config, args.runtime_artifact)
    dataset = args.dataset
    if dataset is None:
        dataset = latest_dataset()
    elif not dataset.is_file():
        raise FileNotFoundError(f"Dataset not found: {dataset}. Run prepare.py first")
    # Read the CSV once: prepare.py can replace it while the Gateway starts, and the
    # recorded hash must describe the references that were actually scored.
    dataset_bytes = dataset.read_bytes()
    dataset_sha256 = hashlib.sha256(dataset_bytes).hexdigest()
    cases = parse_cases(dataset_bytes)[: args.limit]
    output = args.output_dir or run_directory(datetime.now(), args.name)
    if output.exists():
        parser.error(f"Output directory already exists: {output}. Wait a second or pass another --name")
    # Fingerprint before the Gateway imports app code, so an edit during startup or the
    # encoder load counts as drift. The output folder does not exist yet; run() ignores it
    # with its own .gitignore, so the Gateway's database there never enters either hash.
    worktree_sha256 = uncommitted_sha256()

    gateway = remote_gateway(args.url) if args.url else local_gateway(config, output / "home")
    with gateway as client:
        encoder = semantic.load_encoder()
        provenance = {
            "git_revision": git_revision,
            # Uncommitted changes affect the result; hash them so runs from different working trees are distinguishable.
            "uncommitted_diff_sha256": worktree_sha256,
            "gateway": "remote" if args.url else "in_process",
            "dataset_path": str(dataset),
            "dataset_sha256": dataset_sha256,
            "source_sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in [Path(__file__), *sorted((HERE / "metrics").glob("*.py"))]},
            "model_selection": args.model or "gateway default",
            "gateway_revision": gateway_revision,
            "runtime_artifacts": artifacts,
            "started_at_utc": datetime.now(UTC).isoformat(),
            "client_retries": 0,
            "encoder": semantic.MODEL,
            "encoder_revision": semantic.REVISION,
            "sentence_transformers_version": version("sentence-transformers"),
            "python_version": sys.version,
            "package_versions": {package: version(package) for package in ("httpx", "langchain", "langgraph", "deerflow-harness", "numpy", "torch", "transformers")},
        }
        summary = run(cases, client, args.model, encoder, output, provenance, max_decisions=args.max_decisions)
        if default_artifacts(config, args.runtime_artifact) != artifacts:
            raise ValueError("Deployment snapshots changed during evaluation; discard this run")
        # Only the in-process Gateway runs this checkout; a remote one loads its own code.
        if config is not None:
            if git("rev-parse", "HEAD") != git_revision:
                raise ValueError("Git revision changed during evaluation; discard this run")
            if uncommitted_sha256() != worktree_sha256:
                raise ValueError("Working tree changed during evaluation; discard this run")
    # Written last, so a rejected run leaves no summary that a comparison could pick up.
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    means = summary["scored_means"]

    def show(value):
        return "n/a" if value is None else f"{value:.4f}"

    print(
        f"\n=== Search query benchmark: {output.name} ===\n"
        f"Model:          {args.model or 'gateway default'}\n"
        f"Backstories:    {len(cases)}\n"
        f"Scored:         {summary['outcomes']['scored']} (coverage {summary['coverage']:.1%})\n"
        f"Direct answer:  {summary['outcomes']['direct_answer']}\n"
        f"Decision limit: {summary['outcomes']['decision_limit']}\n"
        f"Errors:         {summary['outcomes']['error']}\n"
        f"Semantic mean:  {show(means['semantic_mean'])}\n"
        f"Lexical mean:   {show(means['lexical_jaccard_mean'])}\n"
        f"Results:        {output / 'results.csv'}\n"
        f"Summary:        {output / 'summary.json'}"
    )
    return int(bool(summary["outcomes"]["error"]))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, ImportError, httpx.HTTPError) as exc:
        sys.exit(f"Benchmark setup failed: {exc}")
