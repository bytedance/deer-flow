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

### File edits

For the built-in `write_file` and `str_replace` tools, rewording the UI
`description` keeps the same retry count. Invalid descriptions such as
`null` stay distinct so the agent can correct them. An explicit `append=false` or
single-edit `replace_all=false` has the same key as omitting the flag. The
path, text, batch edits, and other arguments still count. These comparisons
leave tool inputs and validation intact, including the ban on `replace_all`
alongside `edits`.

A first-match replacement can return `OK` six times while replacing six
different occurrences. For such an edit the detector also compares the
target's full-file digest from the last successful `read_file` in the
window. A ranged read carries the same digest. A successful write invalidates
older marks. A missing or conflicting mark keeps the previous retry count
until a fresh read establishes a change. Returning to a previously observed
version reuses its count. A write that leaves the target unchanged, including
a write to another file, preserves the retry count for a failing edit.

This uses the read-before-write mark already attached to the result. It
performs no file I/O and grants no permission to write. If no usable mark
was ever observed, the call and result still count. Appends, overwrites,
batch edits, replace-all, and replacements that put the search text back
also use the call and result. This keeps repeated appends bounded even as
the file grows.

Within the sliding window, a new file version can allow another attempt
without clearing completed failures of the same first-match edit. With the
defaults, five confirmed failures in repeated call sets block the sixth
attempt, even if every reread finds a different version. The ordinary
same-version check can still block the fifth. A successful replacement
ends that edit's streak even when it runs separately. Parallel edits that
take turns failing do not share a streak.

For the same `write_file` or `str_replace` request, different error classes
count together even after a write. For example, switching from `NotFoundError`
to `PermissionError` does not restart the count. Verification commands can
still distinguish changed error classes after an edit.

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

An `A → B → A → B` alternation can revisit the same two targets with different
arguments. Exact repeats still accumulate in the sliding window. The cycle
layer requires a repeating error step. A cycle step is keyed by a semantic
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
   command/file/URL tools). Successful `grep` calls must also use the same
   file scope. The built-in sandbox matches `*.py` and `**/*.py` at any
   depth, so they count together. In patterns with a slash, redundant `.`
   segments and repeated separators are ignored, and consecutive `**`
   segments count as one. The root-only `./*.py` and a different extension
   such as `*.yaml` each count separately.
   Changing only `max_results` keeps the same search scope. Repeated errors
   such as an invalid regex still count across filters.

   Tokenization preserves Unicode words
   (including accented Latin, Cyrillic, and Korean) and splits Han/Kana
   runs into character bigrams (with single-character fallback). In CJK text
   single letters and digits also count, so `F 股价` and `T 股价` remain distinct.
   ASCII-only tokenization is unchanged.

   For successful `web_search` calls without Han, Kana or Hangul, similar
   queries can still name distinct targets. Each search must have a
   double-quoted phrase absent from the other query. For example,
   `"bump langgraph from 1.2.9 to 1.2.13"` and `"bump langgraph from 1.2.9 to 1.2.14"`
   get separate attempts even if earlier searches returned `[]`. If a query
   returns to a previous target, results seen for that target count across
   similar searches again. This prevents rotating the same few phrases from
   resetting the limit. Moving the quotes, changing case or whitespace, or
   adding common qualifiers such as `tips` and `docs` can still count as retries.
   If an earlier search had no quotes or quoted only a qualifier, a later
   quoted search can reuse its result for loop detection when the full
   normalized queries match.
   Unbalanced or escaped quotes fall back to the usual similarity check.

   Successful searches containing Han, Kana or Hangul also have to agree on
   one ordered target, including filters such as `time_range`. A final comparison
   cannot combine earlier searches just because it overlaps with each of them.
   Warnings for the same empty result are deduplicated per target.

   The comparison ignores case and a small set of common qualifiers, such as
   `最新` before or after a weather query and `tips` in an English phrase.
   A separate year stays in the target when a qualifier is joined to a
   single CJK phrase. For example, `最新北京今日天气预报 2026` matches
   `北京今日天气预报 2026` but not the same search for another year.
   Short rewrites can still fall below the similarity threshold.

   An English word embedded in the query can be a name. Dropping it
   requires a matching successful search without that word in the current
   window and enough English context. A separate suffix after a CJK
   title or version can vary when the base contains at least two distinct
   English words and more English letters than other letters. Years and
   versions stay in the target but do not count toward either language.
   Otherwise a suffix can extend a known query without replacing a previous
   identifier. Paired quotes preserve the query after whitespace normalization.
   Apostrophes inside English words do not count as quotes.

   This heuristic can miss rewordings, especially when the first search
   already contains an ambiguous name. The jitter comparison never edits
   tool arguments. Cycle detection ignores case and retains the ordered words
   and filters, including modifiers.
2. **Consecutive identical-error stagnation**: even when a model varies shell
   commands or queries widely (Jaccard below threshold), repeatedly hitting the
   exact same concrete error signature (e.g. `ModuleNotFoundError`, `HTTP_403`)
   attributed to that specific tool with no intervening file write or success
   triggers the same warn/hard-stop thresholds and resets immediately after any
   file edit or success. In a batch of parallel calls, one successful call of
   the tool counts as a success unless it repeats an earlier call with the same
   result. That is decided once, when the batch finishes, against the calls
   still in the window. A success whose output differs every time, such as a
   passing test run that prints its duration, therefore always counts as new and
   keeps resetting the streak. Unclassified `error_type="unknown"` exits stay on
   Layer 1 exact-call detection rather than merging across unrelated commands.
3. **Unconverged cross-edit error churn**: a single error-class change across a
   file edit counts as progress, but repeatedly editing and failing on the same
   target with zero passing runs — either oscillating back to an earlier error
   class (e.g. `TypeError -> KeyError -> TypeError`) or churning through
   unbounded distinct failure classes — still escalates to a warning and hard
   stop until a passing run resets the streak. A parallel success of the same
   tool resets it too, under the same rule as in item 2: `git diff` next to a
   failing test run resets the streak whenever its output is new.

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
