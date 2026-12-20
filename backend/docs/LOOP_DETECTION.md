# Loop detection lifecycle

`LoopDetectionMiddleware` owns call-pattern detection. Its place in the chain
and audit contract are documented in the
[middleware guide](../packages/harness/deerflow/agents/middlewares/AGENTS.md).

## Run-scoped state

Hash histories, frequency windows/counters, and frequency-metric reporting
sets share a `(thread_id, run_id)` key. This gives a fresh budget to each user
run when a compiled graph is cached and reused, while keeping one budget
across repeated graph entries belonging to the same Gateway run (including
hidden goal continuations). `after_agent` clears only transient pending
warnings for its own scope, not those histories; the sync/async
`before_agent` hooks remain topology-preserving no-ops and must not delete a
sibling run's pending warning. Direct LangGraph embedders may omit
`context.run_id`; that fallback is anchored to the invocation's shared
`Runtime.control` object and mapped to an opaque generated ID, because
LangGraph replaces `Runtime` per node and CPython can reuse freed object
addresses. `after_agent` releases the anchor mapping, while the bounded map
covers abnormal exits. The compatibility-named
`max_tracked_threads` limit bounds run scopes, and `reset(thread_id)` clears
every retained run scope for that thread.

## Decision ordering

Hash-based loop decisions are evaluated before the frequency metric is updated.
A hash warning does not prevent the remaining tool names in the same response
from being counted. Frequency thresholds only emit INFO metrics with
`action="observe_only"`; they never enqueue a model warning, strip tool calls,
or set a stop reason. The hash warning and hard-stop behavior remains scoped to
identical calls whose results show no progress.

A result is compared by the data the tool returned. The `id` of a standard
LangChain content block is ignored, because LangChain generates a fresh one for
each block it builds (every MCP result has them); an `id` anywhere else is part
of the data. A result that `ToolOutputBudgetMiddleware`
replaced is compared by the `source_sha256` its transform-trail entry records
for the replaced output, because the preview names a per-call file.

The lead agent applies the subagent call limit before loop detection, so the
detector reconciles results against the admitted batch. A successful
`write_file` or `str_replace` invalidates the predicted result for older
reads of the same path. The next read observes the current version and
completed results remain in the repetition window.

## Detection layers

Three layers report through `_LoopDecision.detection_layer`, and each one keeps
its own thresholds:

| Layer | Catches | Warn | Hard stop |
| --- | --- | --- | --- |
| `identical_call_set` | the same tool call and the same result, again | 3 occurrences | configured `hard_limit` |
| `pingpong_cycle` | a period-2/3 pattern that returns to an earlier state | 2 cycles | 3 cycles |
| `jitter_stagnation` | one tool called with near-identical arguments and no new information | 3 calls | 5 calls |

Layers are evaluated in that order and the first triggered decision wins.

## Ping-pong cycles

An `A → B → A → B` alternation has no two identical consecutive calls, so the
hash layer never accumulates a count. A cycle step is keyed by a semantic
signature rather than the call hash: the tool names, the normalized target
(file path, command, or URL), and — for a result that failed — the error
signature. Two consecutive occurrences of the same signature mean the run
re-entered a state it already left, which is what the cycle check counts.

## Jitter stagnation

The jitter layer covers three stagnation modes on `_JITTER_TRACKED_TOOLS`:

1. **Argument-jitter similarity**: extracts a normalized token set per call and
   compares calls in the sliding window with Jaccard similarity; at or above
   `jitter_similarity_threshold` (0.55) calls count as the same attempt when the
   outcome adds nothing (same concrete error signature, or unchanged non-error
   result for `web_search` rewordings or matching normalized targets on
   command/file/URL tools). Tokenization preserves Unicode words
   (including accented Latin, Cyrillic, and Korean) and splits BMP CJK/Kana
   runs into character bigrams (with single-character fallback). In CJK text
   single letters and digits also count, so `F 股价` and `T 股价` remain distinct.
   ASCII-only tokenization is unchanged.

   For successful CJK/Kana `web_search` calls, shared text alone is insufficient.
   The detector groups matching results around a **previously executed query**
   with the same filters and word order. The pending query and counted variants
   must repeat that query or append qualifiers to it. For example, after
   `deerflow prompt cache guide 中文`, adding `tips` or `docs` can count as jitter.
   Replacing the city in `北京 年度统计公报` or combining independent stock searches
   does not establish a common query. Numeric, single-letter and uppercase
   suffixes are treated conservatively as potential identifiers. This heuristic
   can miss rewrites without an observed base and cannot always distinguish an
   appended name from a qualifier.
2. **Consecutive identical-error stagnation**: even when a model varies shell
   commands or queries widely (Jaccard below threshold), repeatedly hitting the
   exact same concrete error signature (e.g. `ModuleNotFoundError`, `HTTP_403`)
   attributed to that specific tool with no intervening file write or success
   triggers the same warn/hard-stop thresholds and resets immediately after any
   file edit or success. Unclassified `error_type="unknown"` exits stay on
   Layer 1 exact-call detection rather than merging across unrelated commands.
3. **Unconverged cross-edit error churn**: a single error-class change across a
   file edit counts as progress, but repeatedly editing and failing on the same
   target with zero passing runs — either oscillating back to an earlier error
   class (e.g. `TypeError -> KeyError -> TypeError`) or churning through
   unbounded distinct failure classes — still escalates to a warning and hard
   stop until a passing run resets the streak.

`read_file` is deliberately outside `_JITTER_TRACKED_TOOLS`. Sequential pages of
one file are near-identical arguments by construction, and `_normalized_read_range`
already folds a ranged read into one comparable window for the hash layer.
Batch work over many files (including successful commands with shared flags that
return identical short output such as `"done"`) never reaches the threshold
because each call names a different normalized target.

## Error signatures

A failed result is not one opaque `"error"` class. `_extract_error_signature`
keeps the most specific exception name (`*Error`, `*Exception`, `*Failure`,
excluding non-fatal `*Warning` diagnostics such as `DeprecationWarning` and
unclassified `error_type="unknown"` metadata) the tool reported, so a run that
moves from `ImportError` to `AssertionError` is progress, not a loop, and
trailing warning output cannot mask the real failure.
