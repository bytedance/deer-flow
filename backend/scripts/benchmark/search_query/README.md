# Search query benchmark

Measures how closely DeerFlow's **first generated `web_search` query** matches human queries for the same information need. Each UQV100 backstory is sent to the production Gateway, which stops before the first search runs, so query formulation can be compared before and after a change without paying for a full search-and-answer run.

## What is measured

For each backstory, the generated query is scored against every human reference and averaged:

- **Semantic mean:** cosine similarity of `sentence-transformers/all-MiniLM-L6-v2` embeddings (pinned revision, CPU).
- **Lexical mean:** Jaccard similarity of unique, case-folded word tokens.

Outcomes are `scored`, `direct_answer`, `decision_limit` or `error`. Means cover scored backstories only; unscored outcomes are never counted as zeros. **Coverage** is the scored fraction.

> These are proxies for agreement with human queries. They do not measure retrieval relevance, answer correctness, latency or cost.

## Files

| File | Role |
| --- | --- |
| `prepare.py` | Verifies the caller-supplied TSV's SHA-256 and derives `runs/<dd-mm-yy>/dataset/uqv100_evaluation_dataset.csv` |
| `run.py` | Runs the evaluation and writes results |
| `gateway.py` | In-process Gateway (default, auth disabled, fresh home) or remote Gateway (`--url`) |
| `metrics/` | `semantic.py` and `lexical.py` similarity functions |

## Quickstart

Run from `backend/`. Requires `config.yaml` at the repo root (`make config`) with a working model.

### Step 1: Download the dataset

Download `uqv100-query-variations-and-estimates.tsv` from [UQV100 on Figshare (article 3180694, version 4)](https://figshare.com/articles/dataset/UQV100_An_IR_Test_Collection_With_Query_Variability/3180694), then pass it to Step 2 with `--input`.

### Step 2: Prepare the evaluation CSV

Replace `<path>` with the file downloaded in Step 1.

```sh
uv run python -m scripts.benchmark.search_query.prepare --input <path>
```

Keeps the five most frequent distinct queries per backstory (NFKC, case-folded, whitespace-collapsed; ties break on query text), joined with `|`. It prints the CSV's path, row count and SHA-256. Rerunning it on the same day replaces that day's CSV.

### Step 3: Run the benchmark

```sh
uv run --with sentence-transformers==5.1.2 python -m scripts.benchmark.search_query.run --name baseline
```

Use `python -m` from `backend/`. Running the file directly (`python scripts/.../run.py`) fails with `No module named 'app'`, because only `backend/` makes the Gateway's `app` package importable.

`run.py` uses the newest prepared dataset unless `--dataset` is given. The exit code is `1` if any backstory errored.

The first run takes longer: uv installs `sentence-transformers` and its dependencies (including `torch`), and the encoder downloads the embedding model (about 90 MB) from Hugging Face. Later runs reuse both caches.

Every backstory makes real model calls. Add `--limit 2` for a quick, cheap check before a full run.

### Step 4: Compare runs

Make your change, rerun Step 3 with another `--name`, and compare the two `summary.json` files. Compare only runs with the same `dataset_sha256`, `case_ids` and model. Without `--model`, `summary.json` records `"gateway default"`; the model actually used is in the `model` column of `results.csv` and in each `runtime-NNNN.json`.

## Options

| Flag | Default | Purpose |
| --- | --- | --- |
| `--name` | none | Label for the run folder |
| `--config` | repo `config.yaml` | Config for the in-process Gateway |
| `--url` | `$DEERFLOW_BENCHMARK_URL` | Use a running Gateway, e.g. `http://127.0.0.1:8001/api`; token from `$DEERFLOW_BENCHMARK_TOKEN` (needs `threads:write`, `runs:create`, `runs:read`) |
| `--dataset` | newest prepared CSV | CSV with `UQV100Id`, `Backstory`, `Top 5 SpelledNormQueries` |
| `--limit` | all | First N backstories |
| `--model` | Gateway default | DeerFlow model name |
| `--max-decisions` | `8` | Assistant checkpoints inspected per backstory |
| `--gateway-revision` | `git rev-parse HEAD` (in-process only) | Revision of the deployed Gateway; required with `--url` |
| `--runtime-artifact NAME=PATH` | none | File to fingerprint (hash only); repeatable. With `--url`, pass the remote Gateway's config files here |
| `--output-dir` | `runs/<dd-mm-yy>/run-<HH-MM-SS>[-<name>]/` | Results directory; must not exist |

## Output

Each run folder (gitignored) contains:

- `results.csv`: one row per backstory with outcome, generated query, scores, thread ID and error, plus the dataset text it was scored against (`backstory`, `human_queries`). Keep it in the ignored run folder.
- `summary.json`: outcome counts, coverage, scored means and provenance.
- `configuration.json`: case IDs, decision limit, context and provenance.
- `runtime-NNNN.json`: per-backstory Gateway run IDs, assembly evidence and checkpoint hashes.
- `home/`: the isolated runtime home of the in-process Gateway. Its database and checkpoints use `home/data/deerflow.db`, so runs never share the normal Gateway database or each other's state. The Gateway reads a copy of `--config` with that storage override from a private, owner-only temporary directory that is deleted when the run ends, so credentials in the config never reach the results; `configuration.json` records the source config's hash. That copy also sets `memory.enabled: false`, so no case recalls an earlier backstory and scores do not depend on case order or `--limit`.

With `--url`, the remote Gateway uses its own memory settings. If memory is enabled there, the benchmark writes backstories into that Gateway's memory and later cases can recall them; point `--url` at a Gateway with memory disabled.

Provenance records the git revision, a hash of uncommitted changes (tracked edits and untracked, non-ignored files; a symlink is hashed by its target path without being followed, and a nested repository, pipe or socket by its name only), dataset and source hashes, encoder revision and package versions. With the in-process Gateway it also hashes the extensions config that Gateway resolves, including a `DEER_FLOW_EXTENSIONS_CONFIG_PATH` override. With `--url`, only `--runtime-artifact` files are hashed, because the remote Gateway loads its own config. The run aborts if any hashed file changes during evaluation, and an in-process run also aborts if the uncommitted changes or the Git revision change.

## Relevant research

| Paper | Connection |
| --- | --- |
| Bailey, Moffat, Scholer and Thomas (SIGIR 2016), [UQV100: A Test Collection with Query Variability](https://www.microsoft.com/en-us/research/publication/uqv100-a-test-collection-with-query-variability-2/) | Source of the backstories and human query variants. The five-reference CSV is a derived snapshot, not the full collection. |
| Zendel, Al Lawati, Rashidi, Scholer and Sanderson (CIKM 2025), [A Comparative Analysis of Linguistic and Retrieval Diversity in LLM-Generated Search Queries](https://research-repository.rmit.edu.au/articles/conference_contribution/A_Comparative_Analysis_of_Linguistic_and_Retrieval_Diversity_in_LLM-Generated_Search_Queries/30843344?file=60391814) | LLM-generated queries retrieve less effectively than human queries, suggesting they may not reflect user intent. |
| Ma, Wanyan, Hettiachchi, Xu and Chan (2026), [The "Curse of Knowledge" in LLM Query Simulation](https://arxiv.org/pdf/2608.25245) | Human queries achieved the highest nDCG@10; queries carrying answer-side knowledge performed worst. |

## Dataset license

UQV100 ([Figshare article 3180694, v4](https://figshare.com/articles/dataset/UQV100_An_IR_Test_Collection_With_Query_Variability/3180694)) has conflicting license metadata (CC BY-NC-SA 3.0 AU in the publisher catalog, CC BY 4.0 on Figshare). Confirm the terms before redistribution. The dataset is not covered by DeerFlow's license and is never committed.
