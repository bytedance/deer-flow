# Summarization recall benchmark

Measures what context compaction costs in recall, not only in tokens. The
benchmark compacts a long transcript with DeerFlow's production summarization
middleware under several retention policies, answers factual questions about
the transcript from the compacted context alone, and grades the answers against
gold answers.

## What it does

1. Loads a transcript and caps it at `--cap-tokens`.
2. Marks the exam's kept tail: the latest messages, up to `exam.tail_tokens`
   (see [The exam](#the-exam)).
3. Writes `--questions` recall questions with gold answers from the whole capped
   transcript, system messages excluded: most from before the kept tail, which
   every policy replaces with its summary, and `exam.n_tail` from the tail. The
   question set is cached and shared by every arm, so the arms' scores are
   comparable.
4. For each policy, compacts a copy of the transcript with
   `create_summarization_middleware(...).compact_state(...)`.
5. Answers every question from the compacted context alone. A judge then grades
   each answer 2, 1 or 0 against the gold answer; the answerer never sees gold.
6. Writes a scorecard of recall against tokens kept, one row per arm.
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
| `--config` | `config.json` | Evaluation config: `protocol`, `repetitions`, `evaluator` sampling for the question writer, answerer and judge, and `exam`, below. |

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

### The exam

All arms answer one exam. Its questions should test the summary, so the writer
gets the transcript with a `=== KEPT TAIL ===` line before the latest messages
and is asked for most questions before that line. `exam` in `config.json` sets:

| Key | Meaning |
| --- | --- |
| `tail_tokens` | Size of the kept tail. Tokens are counted backward from the last message with the middleware's default counter, skipping system messages; the message that reaches the limit joins the tail, and a tail that would start with tool results starts at the AI message that made the calls. |
| `n_tail` | Questions from the kept tail. They are a sanity check: every arm should answer them. |
| `n_brief` | Most questions about the user's first message, which every summary keeps. |

Choose `tail_tokens` at least as large as the longest tail of any policy you
run, with a margin: a `messages` policy keeps a different number of tokens on
each transcript. Then every question before the line is answered from the
summary under every policy. A policy that kept such a question word for word
is counted in `before_kept_verbatim` and printed as a warning; raise
`tail_tokens` and run again. Only the question writer sees the marker. The
marker must survive the 600,000-character cut for question writing, or the run
stops.

Before caching, a question is dropped unless its `q`, `gold` and `where` are
non-empty, `where` is found in a message (case and whitespace ignored), and
`gold` is inside `where`. Its message is the last one holding `where`, and its
region is `tail` from the kept tail on, else `before`. Questions about the
user's first message past `n_brief` are dropped. The exam takes
`--questions - n_tail` questions from before the tail and `n_tail` from it,
fills a short region from the other, and numbers them `q01`, `q02`, ... in
transcript order. Each dropped reason, a region count other than the one
asked for, and fewer than `--questions` questions are printed as warnings; a
reply that is not a list, or leaves no usable question, stops the run and
caches nothing. Settings that leave nothing before the tail, or `n_tail` not
below `--questions`, stop the run before any model call.

### Scoring

The judge grades each answer 2, 1 or 0 against the gold answer. A judge reply
scores 0 unless it is a JSON object whose `score` is one of those values, as a
number or a numeric string. Recall for one repetition is
`100 * sum(scores) / (2 * questions)`. The scorecard row holds the mean recall,
`recall_pct_min`, `recall_pct_max`, every repetition's recall and scores, and the
mean of `after_tokens`, `after_msgs` and `compress_seconds`.

`recall_pct_before` is recall over the questions before the kept tail, which
every policy answers from its summary: compare policies on it.
`recall_pct_tail` is recall over the tail questions; below 100% points at the
answerer or judge, not at compaction. Each is `null` when its region has no
question. A policy row also holds `before_kept_verbatim`, the most such
questions it kept word for word in any repetition.

### Output files

| File | Holds |
| --- | --- |
| `questions-<qkey>.json` | Questions with their id, gold answer, quote, message index and id, and region (transcript text). |
| `uncompacted-<rkey>-r<i>.json`, `policy-<name>-<pkey>-r<i>.json` | One repetition: its summary row plus every question's id, region, gold, answer and grade, and for a policy whether it kept the question's message word for word (transcript text). |
| `scorecard-<rkey>.json`, `scorecard-<rkey>.md` | One row per arm. |
| `run-<rkey>.json` | Provenance, no transcript text: transcript SHA-256, file name and source (`synthetic`, generator settings, or `real.py`'s thread and checkpoint ids), cap and question counts, default and summary model records (name, model id, sampling settings), the run-profile model record (name, provider class, model id, `context_window`, `profile`), evaluator and exam settings, the kept tail (first message index, message and token counts), questions per region, the question set's SHA-256, summarization config, git revision, dirty flag and worktree hash, protocol, repetitions, policies, prompt hashes and both keys. |

### Cache

With `--resume`, a file that already exists in `--out` is read instead of
recomputed. Without it, an existing `--out` folder stops the run before any
model call, so a new run never mixes with an old one by accident.

- The questions key covers the transcript bytes, the cap, the question count,
  the question prompt, the default model record and the evaluator and exam
  settings. The writer is not deterministic, so two folders with the same key
  can hold different exams: compare policies within one folder, and check
  `questions_sha256` in `run-*.json`.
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
- The kept tail is one size for every policy. A policy that keeps more than
  `exam.tail_tokens` answers some "before" questions word for word
  (`before_kept_verbatim`).
- The question writer is asked, not forced, to spread questions across the
  part before the tail; the exam is checked only for each question's region.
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
