# Summarization recall benchmark

Measures what context compaction costs in recall, not only in tokens. The
benchmark compacts a long transcript with DeerFlow's production summarization
middleware under several retention policies, answers factual questions about
the transcript from the compacted context alone, and grades the answers against
gold answers.

## What it does

1. Loads a transcript and caps it at `--cap-tokens`.
2. Writes `--questions` recall questions with gold answers from the whole capped
   transcript, system messages excluded. The question set is cached and shared
   by every arm, so the arms' scores are comparable. Before caching, items
   without a non-empty `q` and `gold` are dropped, with a warning when fewer
   than `--questions` remain; a reply that is not a list, or leaves no usable
   question, stops the run and caches nothing.
3. For each policy, compacts a copy of the transcript with
   `create_summarization_middleware(...).compact_state(...)`.
4. Answers every question from the compacted context alone. A judge then grades
   each answer 2, 1 or 0 against the gold answer; the answerer never sees gold.
5. Writes a scorecard of recall against tokens kept, one row per arm.
   `--also-uncompacted` adds a control arm answered from the full transcript.

Question writing, answering and judging call
`deerflow.utils.oneshot_llm.run_oneshot_llm` with the first model in
`config.yaml`. Compaction uses the summarization model from `config.yaml`. A run
therefore needs a configured provider and spends real tokens: one question
writing call, plus an answer call and a judge call per question, per arm, per
repetition.

## Usage

Every command below runs from `backend/`. Keep transcripts and every `--out`
folder under `scripts/benchmark/summarization_recall/runs/`: that folder is
gitignored, and transcript, question, gold and answer files hold session text.

### Making a transcript

Synthetic (no provider, no database). One fact is planted every 10th turn; the
default 150 turns plant 15, one per question at `--questions 15`. The file is
labelled `"synthetic": true` with its generator settings:

```bash
uv run python scripts/benchmark/summarization_recall/transcripts/synthetic.py \
    --out scripts/benchmark/summarization_recall/runs/synthetic_transcript.json \
    [--turns 150] [--seed 7]
```

Real, from a DeerFlow checkpoint database. `real.py` opens the database
read-only, follows `parent_config` back from the head checkpoint (the newest
root checkpoint, or `--until`) and merges the messages of that history by
message id, dropping todo reminder messages. Checkpoints on other branches, such
as those of a cancelled or rolled-back run, are not read. A message edited in a later
checkpoint keeps its first position and takes its newest content. It needs
`database.checkpoint_channel_mode: full` and stops with an error on a delta-mode
database, whose checkpoints do not store the message list. Run it against a copy
of the database and pass `--until` to pin the snapshot:

```bash
uv run python scripts/benchmark/summarization_recall/transcripts/real.py \
    <path/to/deerflow.db> <thread_id> \
    scripts/benchmark/summarization_recall/runs/real_transcript.json \
    [--until <checkpoint_id>]
```

### Running

```bash
uv run python scripts/benchmark/summarization_recall/runner.py \
    --transcript scripts/benchmark/summarization_recall/runs/synthetic_transcript.json \
    --out scripts/benchmark/summarization_recall/runs/<run_name> \
    --also-uncompacted --policies current,msgs10,tok8k
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--transcript` | required | Transcript JSON: `{"messages": [...]}` or a bare list. OpenAI chat dicts and LangChain message dicts are accepted; every tool call needs exactly one result. |
| `--out` | required | Results folder. The run stops if it already exists, unless `--resume` is passed. |
| `--resume` | off | Reuses an existing `--out` folder and reads the files already there as a cache. |
| `--cap-tokens` | `500000` | Keeps the transcript's first messages up to this approximate token count (never fewer than 11 at this step), then cuts at the first tool call whose result was dropped. |
| `--questions` | `15` | Number of questions to write. |
| `--policies` | `current` | Comma-separated policy names from `policies.py`. An unknown name is printed and skipped. |
| `--also-uncompacted` | off | Adds the `uncompacted` arm, answered from the full transcript. |
| `--config` | `config.json` | Evaluation config, below. |

`report.py <results_dir>` prints the newest `scorecard-*.json` in that folder as
a table and rewrites its `.md`.


### How a policy is run

`policies.py` maps a name to an optional `keep` tuple:

| Policy | `keep` |
| --- | --- |
| `current` | the `keep` in `config.yaml` |
| `msgs10`, `msgs20` | the last 10 or 20 messages |
| `tok8k`, `tok16k` | the last 8,000 or 16,000 tokens |

Each repetition builds the middleware with `create_summarization_middleware`
(memory flush and task-history archiving off), then calls
`compact_state(force=True, raise_on_failure=True)` on a copy of the transcript.
The answerer reads the summary as the resumed lead agent does: redacted under
the configured PII policy and rendered by `DurableContextMiddleware` into its
data block, which keeps the first and last parts of a summary longer than the
render budget and drops the middle. The block is inserted after the leading
system messages. A failed summary stops the run. When there is nothing to compact under a policy,
the transcript is answered unchanged.

### Scoring

The judge grades each answer 2, 1 or 0 against the gold answer. A judge reply
scores 0 unless it is a JSON object whose `score` is one of those values, as a
number or a numeric string. Recall for one repetition is
`100 * sum(scores) / (2 * questions)`. The scorecard row holds the mean recall,
`recall_pct_min`, `recall_pct_max`, every repetition's recall and scores, and the
mean of `after_tokens`, `after_msgs` and `compress_seconds`.

### Output files

| File | Holds |
| --- | --- |
| `questions-<qkey>.json` | Questions with gold answers and quotes (transcript text). |
| `uncompacted-<rkey>-r<i>.json`, `policy-<name>-<pkey>-r<i>.json` | One repetition: its summary row plus every question, gold, answer and grade (transcript text). |
| `scorecard-<rkey>.json`, `scorecard-<rkey>.md` | One row per arm. |
| `run-<rkey>.json` | Provenance, no transcript text: transcript SHA-256, file name and source (`synthetic`, generator settings, or `real.py`'s thread and checkpoint ids), cap and question counts, default and summary model records (name, model id, sampling settings), the run-profile model record (name, provider class, model id, `context_window`, `profile`), evaluator settings, summarization config, git revision, dirty flag and worktree hash, protocol, repetitions, policies, prompt hashes and both keys. |

### Cache

With `--resume`, a file that already exists in `--out` is read instead of
recomputed. Without it, an existing `--out` folder stops the run before any
model call, so a new run never mixes with an old one by accident.

- The questions key covers the transcript bytes, the cap, the question count,
  the question prompt, the default model record and the evaluator settings.
- The results key adds the summarization config, the summary model record, the
  run-profile model record, the answer and judge prompts, and the git state: the
  revision plus a hash of
  `git diff HEAD` and every untracked, non-ignored file. A code change, committed
  or not, therefore re-runs compaction, answering and judging, and keeps the same
  questions.
- The run-profile model sizes compaction: fraction triggers and `keep` resolve
  against its window. The benchmark passes no run model, so this is the default
  model, as in production. Its record is in the results key because
  `config.yaml` is gitignored and a new `context_window` would not change the git
  state.
- Each repetition has its own file, so raising `repetitions` reuses the runs
  already done.
- The git state is read once at the start, so an edit made during a run is not
  detected.

### What it does not measure

- One model writes the questions, answers them and grades them.
- Questions come from the whole transcript, including the tail every policy
  keeps verbatim, so they include questions every policy can answer.
- Contexts are cut to 600,000 characters for question writing and 900,000 for
  answering; the middle is elided beyond that, also in the `uncompacted` arm.
- An AI message with empty text is skipped, so tool-call arguments are not part
  of the questions or the answer context.

### Offline tests

```bash
uv run pytest tests/test_bench_summarization_recall.py -q
make test-benchmark
```

The tests run `runner.main()` with a real `ChatOpenAI` on a fake HTTP transport and a test config, and run
`real.py` against a temporary SQLite checkpoint database written by a LangGraph
graph on `ThreadState`. They need no network, credentials or `config.yaml`.
