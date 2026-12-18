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

The hard limit runs before dispatch, when only earlier results are known.
Warnings can wait for the actual result. The model wrapper checks the latest
batch against the stored messages before adding a warning to the request.
When compaction removes the batch first, the lead, subagent and SDK
feature builders use a pre-summarization hook to account for its results. Any warning
stays queued until the model call. Custom chains that use both middlewares
can register the same hook with
`summarization.add_before_summarization_hook(loop.before_summarization)`.
A direct return settles the batch without warning the next graph entry.
Calls without an assistant message ID retain call-only detection.

Every admitted tool name still counts toward frequency metrics. These emit
INFO logs with `action="observe_only"` and do not change control flow.

A result is compared by the data the tool returned. The `id` of a standard
LangChain content block is ignored, because LangChain generates a fresh one for
each block it builds (every MCP result has them); an `id` anywhere else is part
of the data. A result that `ToolOutputBudgetMiddleware`
replaced is compared by the `source_sha256` its transform-trail entry records
for the replaced output, because the preview names a per-call file.
For `list_background_tasks`, a poll updates each task's `updated_at` even
when its status stays the same. Only the comparison omits that field.
The result still shows the timestamp, including when stored in a file.

The lead agent applies the subagent call limit before loop detection, so the
detector reconciles results against the admitted batch. A successful
`write_file` or `str_replace` invalidates the predicted result for older
reads of the same path. A new edit gets a verification read. If both
the read batch and every invalidating write batch have already reached
the limit with unchanged results, the next repeat stops. This also covers
a batch that reads and writes the same file.
