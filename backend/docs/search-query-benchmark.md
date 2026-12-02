# Evaluating generated search queries

The [search query benchmark](../scripts/benchmark/search_query/README.md) compares
the lead agent's first web-search query with the human references associated
with the same dataset backstory. It reports semantic and lexical similarity.
Human baselines and retrieval effectiveness are outside this evaluation.

Datasets are caller-supplied and are not distributed with the benchmark. The
caller downloads the UQV100 query-variations TSV (Figshare article 3180694,
version 4) and passes it to `prepare.py` with `--input`. `prepare.py` refuses
any file whose SHA-256 differs from the pinned value before parsing it, then
derives the five-reference CSV. The runner uses the newest prepared CSV, or the
one given with `--dataset`. It reads that CSV once, scores the cases from those
bytes and records their SHA-256 as `dataset_sha256` in run provenance. Compare
only runs with the same `dataset_sha256`. The benchmark README documents the
license metadata and the derivation. Keep source files and derived CSVs outside
the repository; offline tests use synthetic fixtures only.

Capture resumes preparatory tool batches on a fresh thread and stops before
executing the first batch containing `web_search`. Subagents are disabled so
delegated searches cannot bypass this breakpoint. A configurable checkpoint
budget bounds preparation; direct answers and exhausted budgets remain visible
as unscored outcomes alongside coverage.

Each run saves its evaluation configuration, deployment artifact hashes and
per-case Gateway assembly evidence. For a remote Gateway (`--url`), supply its
revision, pass its config files with `--runtime-artifact` and retain the
original snapshots privately; local config files are not hashed, because the
remote Gateway does not load them. The local Git revision identifies the runner
only. The in-process Gateway hashes `config.yaml` and the extensions config it
resolves, including a `DEER_FLOW_EXTENSIONS_CONFIG_PATH` override. The
uncommitted-changes hash covers tracked edits and untracked, non-ignored files.
It hashes a symlink by its target path without following it, and records a
nested repository, pipe or socket by name only, so none of them aborts the run.
A run aborts if a hashed file changes. Host evidence supplies effective
sampling parameters and fingerprints; its keyed fingerprints are comparable within a worker
lifetime. Retained artifact hashes identify deployments across restarts.
The in-process Gateway stores its database and checkpoints under the run's
`home/`, so runs never share the normal Gateway database or each other's state.
It reads its config from an owner-only temporary copy that is deleted when the
run ends; only the source config's hash is kept. That copy disables memory, so
no case recalls an earlier backstory and scores do not depend on case order. A
remote Gateway keeps its own memory settings; with memory enabled there, the
benchmark writes backstories into its memory, so use one with memory disabled.
Runtime files contain human/system context, including dates and any memory a
remote Gateway injects, and `results.csv` holds the scored dataset text. Both
belong in ignored local directories. See the benchmark README for commands,
required token scopes, output schemas and reproduction limits.
