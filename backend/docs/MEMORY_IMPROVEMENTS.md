# Memory System Improvements

This page covers DeerMem, DeerFlow's default memory backend. For setup and
configuration, see the [Long-Term Memory guide](../../docs/guide/memory.md).

## What enters the memory block

When memory and automatic injection are enabled,
[`DeerMem.get_context()`](../packages/harness/deerflow/agents/memory/backends/deermem/deer_mem.py)
supplies the contents of the lead agent's `<memory>` block. The user's agents
share summaries. Each agent has its own facts for that user.

| `memory.mode` | Automatic injection | How the agent gets facts |
| --- | --- | --- |
| `middleware` (default) | `User Context` and `History` summaries, plus a `Facts` section when facts fit | DeerMem selects facts when it builds the block. |
| `tool` | The same summaries only | The agent calls `memory_search` or, for a known fact ID, `memory_get`. |

### When the block changes

[`DynamicContextMiddleware`](../packages/harness/deerflow/agents/middlewares/dynamic_context_middleware.py)
builds the full reminder when the thread has no date reminder. It takes the
query from the latest eligible user message (first 1,000 characters).
For uploads it uses the original request, excluding file descriptions. If
DeerMem returns content, the middleware inserts it as a separate
`HumanMessage` before the user's request.

While the date reminder remains in history, a topic change or an edit to
stored facts does not refresh the block. A new day triggers only a date
update. This also applies when the first turn had no memory to inject.

Setting `memory.injection_enabled` to `false` prevents new blocks in either
mode. It leaves earlier blocks in the thread's checkpoint. A custom agent's
`memory_enabled: false` also removes the middleware's saved memory messages
when that agent resumes the thread.

## Fact ranking and search

DeerMem reads its [ranking and budget settings](../packages/harness/deerflow/agents/memory/backends/deermem/deermem/config.py)
from `memory.backend_config`. By default, it ranks facts for injection by
descending confidence within each budget group.

Search uses the configured `retrieval_adapter` (SQLite FTS5 by default).
DeerMem falls back to a case-insensitive substring match if the adapter
is disabled (`""`), the lookup fails or it returns no results. A custom
adapter that fails to load can prevent DeerMem from starting.

Set `memory.backend_config.retrieval_relevance_enabled` to `true` to enable
[query-aware ranking](../packages/harness/deerflow/agents/memory/backends/deermem/deermem/core/relevance.py).
DeerMem combines confidence with coverage of distinct query terms. Inverse
document frequency (IDF) gives more weight to terms that occur in fewer facts.
`retrieval_relevance_weight` controls the blend (default `0.5`). A positive
`retrieval_diversity_weight` penalizes near duplicates (default `0`).

- **Injection** uses this ranking when the query contains text. A missing
  or blank query keeps confidence ordering.
- **Search** bypasses the adapter and leaves indexing configured. DeerMem
  ranks all facts in scope after applying any category filter and returns
  up to `top_k` results. There is no minimum relevance score, so a fact can
  appear even if no query terms match. A blank query returns no results.

### How facts fit into the token budget

[`format_memory_for_injection()`](../packages/harness/deerflow/agents/memory/backends/deermem/deermem/core/prompt.py)
selects facts in two groups.

1. Facts in `guaranteed_categories` (default `["correction"]`) go first, up to
   `guaranteed_token_budget` (default 500 tokens).
2. Regular facts use what remains of `max_injection_tokens` (default 2,000)
   after summaries, formatting and selected guaranteed facts.

Selection stops within each group at the first line that does not fit. For
example, if the top correction takes 540 tokens, DeerMem omits it and all
lower-ranked corrections under the default 500-token limit. Regular facts
can still appear.

To protect selected guaranteed lines when summaries are long, the final
truncation limit is `max_injection_tokens` plus the actual token count of
those lines. The memory body can therefore exceed 2,000 tokens.

The default `token_counting` setting uses `tiktoken` with `cl100k_base`. If the
encoding is unavailable or counting fails, DeerMem estimates tokens from
character counts (roughly two CJK characters or four other characters per
token). Set `token_counting` to `char` to use this estimate offline.

### Historical note

An earlier version of this page proposed TF-IDF cosine similarity against a
`current_context` input. The author [dropped the experiment](https://github.com/bytedance/deer-flow/issues/1059#issuecomment-4036645152).
The proposed `similarity_weight` and `confidence_weight` settings do not apply
to the lexical ranking introduced in [#5251](https://github.com/bytedance/deer-flow/pull/5251).

## Extraction cost gate (opt-in, off by default)

These settings govern passive extraction. In `tool` mode, DeerMem skips
`MemoryMiddleware` for ordinary turns. Explicit memory tool calls do not
go through the pre-screen.

`memory.prescreen` decides whether a batch of new conversation is worth paying
for the extraction LLM call; `memory.signal_classification` adds model hint
labels (and, in one narrow case, vetoes a skip). Both are off by default, and
`off` resolves no class path, constructs no provider and validates no credential.

Modes:

| Setting | Modes | Effect |
|---|---|---|
| `memory.prescreen.mode` | `off` / `shadow` / `enforce` | `shadow` records the verdict and extracts as usual; `enforce` lets a low-probability batch skip the call **and advance the watermark** (that batch is then consumed as "nothing durable here") |
| `memory.signal_classification.mode` | `off` / `shadow` / `hints` | `shadow` records labels only. In `hints`, a `reinforcement` or `correction` label adds an extraction hint and vetoes a pre-screen skip in `enforce` mode. |
| `memory.signal_classification.combine` | `auto` / `always` / `never` | `auto` shares a request only if both providers support it and their effective client settings, `max_state_chars` and cache settings match. With both providers enabled, `always` rejects incompatible settings at construction. `never` keeps requests separate. |

Both `mode` values are written quoted in `config.example.yaml` (`mode: "off"`).
Unquoted `off` is still accepted — YAML parses it as a boolean and both fields
normalize that back to `off` — but a quoted value says what an operator means.

A failed, timed-out or inconclusive pre-screen leaves extraction enabled.
The [coordinator](../packages/harness/deerflow/agents/memory/signals/coordinator.py)
checks each provider's `max_state_chars` against the **formatted** batch.
Formatting already keeps only the first and last 500 characters of messages
longer than 1,000 characters. If the batch still exceeds a provider's limit,
the coordinator bypasses that provider without further truncation.
The pre-screen controls cost. All checks on memory writes still apply.

- The emergency flush before summarization and the shutdown drain bypass
  both providers.
- The coordinator bypasses **only the pre-screen** if it detects a
  deterministic signal anywhere in the batch or if `staleness_review_enabled`
  or `consolidation_enabled` is true. Signal classification can still run.
  Rule-based hints use only the last six messages. With
  `memory.backend_config.staleness_review_enabled` at its default of `true`,
  even a pre-screen in `shadow` mode receives no batches.
- An active [project memory](../../docs/guide/projects.md#project-memory)
  pool vetoes a skip because the extraction call also processes project facts.

**Egress.** The built-in providers, TypeSafe (Jev) and OpenAI Decisions,
send formatted conversation text (user and final assistant turns) to their
configured endpoints. This can send data beyond the extraction model.
They do not attach stored memory, fact IDs or tool arguments. When PII
redaction is enabled, `MemoryMiddleware` redacts the queued copy. Text may
still contain file paths or credentials. Set both modes to `"off"` to stop
these requests.

### Before `enforce`

Collect one DeerMem `extraction_callback` payload per line in `shadow.jsonl`
with the pre-screen in `shadow` mode. Add `trivial_only` for the offline
baseline, human labels (`stratum` or `labels`) and manual review annotations
(`reviewed` and optionally `review_outcome`).

Have the collector add a boolean `project_pool_active` field to each record.
Report batches with an active project pool separately. They still require
the shared extraction call even when the pre-screen returns `skip`.

Compare the pre-screen and the offline heuristic only on batches where
`enforce` could skip extraction. With signal classification in `off` or
`shadow` mode, run the [evaluation](../scripts/eval_memory_prescreen.py)
from `backend/` with the following filter and publish the results.

```sh
uv run python scripts/eval_memory_prescreen.py --records shadow.jsonl \
  --label project_pool_active=false --json report.json
```

The script computes `miss_rate` over skip verdicts from live provider calls
with a known outcome. It excludes cache hits and local fallbacks. A skip
counts as a miss if `mutations_accepted > 0` or `review_outcome` is
`worth_remembering`.

`mutations_accepted` counts fact changes only. Check for valuable updates
to summaries such as `user.workContext`. If a skip would lose such an update,
set `reviewed: true` and `review_outcome: worth_remembering` so the script
counts the miss even when the counter is zero.

- By default, both `miss_rate` and its one-sided 95% upper confidence bound
  must be at most 1%. Even with zero misses, the bound requires at least
  299 scored skips.
- Each of the identity, preference and correction groups must have scored
  skips and zero misses.
- Review at least 200 skips by hand and confirm none was worth remembering.
  These skips can also count toward the confidence bound.
- Report unscored records and their reasons. Malformed input lines fail the check.
- Report calls and tokens saved and p50/p95 verdict latency. The pre-screen
  must save more calls than the offline heuristic on the same records.
  The heuristic skips only when `trivial_only` is true and `prescreen.signals`
  is empty. Partial coverage of scored skips yields `INSUFFICIENT`.
- To estimate extraction tokens saved, sum `token_usage` totals only for
  the records counted in `model.saved_calls` (eligible, scored network skips
  with no miss). Report the number of these skips with missing usage separately.
  The CLI's `model.tokens.total` covers all network verdicts, including
  `extract` decisions.

`skip_threshold` (0.2) and `hint_threshold` (0.5) are provisional and unmeasured.

**Online `hints` is a different gate.** Signal classification needs its
own independently human-reviewed dataset, a pre-registered maximum
allowed increase δ with a confidence upper bound and per-stratum sample sizes,
and a `veto_recovered_facts` benefit reading built on human-confirmed recovered
facts. The pre-screen evaluation above measures none of that, so its gates
approve `enforce` only; `hints` stays `off`/`shadow` until that evidence exists.

## Validation

From `backend/`, run the offline tests for injection, ranking, search and
reminder reuse.

```sh
uv run python -m pytest -q \
  tests/test_memory_prompt_injection.py tests/test_memory_relevance_retrieval.py \
  tests/test_deermem_self_contained.py tests/test_dynamic_context_middleware.py
```

To check the cost controls and evaluation script, run the following tests.
Enabling `enforce` still requires the shadow evaluation above.

```sh
uv run python -m pytest -q \
  tests/test_memory_prescreen.py tests/test_memory_prescreen_eval_script.py
```
