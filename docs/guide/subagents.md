# Sub-Agents

## Optional checkpoint history

The Gateway can save checkpoint history for ordinary subagent executions. This
is disabled by default.

The default configuration already sets `database.backend` to `sqlite`.
Keep the `database:` settings unchanged. In `config.yaml`, set
`subagent_runtime.checkpoint_enabled` to `true`:

```yaml
subagent_runtime:
  checkpoint_enabled: true
```

Restart the Gateway for the change to take effect. Parent and child checkpoints are saved in the same SQLite database selected by the host. When the host uses the default `database:` configuration, this is `deerflow.db` under `database.sqlite_dir`.

This option currently supports SQLite; PostgreSQL and memory storage are not
supported. Both `full` and `delta` checkpoint channel modes are supported. Keep
the database on persistent storage to retain history across Gateway or
container restarts. This option is independent of `run_events.backend`, which
can remain `memory`.

The Gateway owns a second saver on the persistent subagent event loop. Subagents
using this checkpoint runtime share it, while the parent keeps its own saver and
both connect to the same checkpoint database. Each child execution gets a
distinct non-root namespace under its parent node. Child messages remain outside
the parent transcript and its root message stream.

The normal `task` delegation flow supplies the required parent graph context.
Calling the executor directly from a parent graph node can also save history
when it inherits that context and uses the installed checkpoint runtime.
This option covers direct delegation from the parent graph. If a subagent
dispatches another subagent, the nested execution runs with checkpoint history
disabled. Tool calls and results within a recorded subagent can still be
retained in its checkpoint history. Checkpoint history for items executed through `batch_task` is not included.

Child checkpoint metadata includes `deerflow_subagent_execution_id` and
`deerflow_subagent_name`, plus `deerflow_parent_run_id` and
`deerflow_subagent_tool_call_id` when those identities are available. Use the
server execution ID to distinguish attempts; provider tool-call IDs can repeat.
The inherited checkpoint parent map retains the parent checkpoint reference.
Readers can use these fields to attribute retained history without inferring
ownership from timestamps. Concurrent children do not have a single global
execution order.

This option stores historical evidence and adds checkpoint writes and storage
usage. It does not add a history UI or automatic subagent recovery. Standalone
embedded clients and direct factories retain their existing checkpoint-disabled
behavior unless they explicitly install the matching checkpoint resource
lifetime around a persistent parent graph.

Child checkpoint history is not automatically pruned by the existing checkpoint
retention policies. Each child execution has its own namespace, whose latest
checkpoint and ancestor chain are protected. Deleting the entire thread is
currently the only supported way to reclaim this history. Storage usage grows
with retained child executions.

The Gateway closes admission and drains child execution, stream cleanup and
checkpoint writes before closing the child saver. The parent saver remains open
through that drain.

### Inspect one thread's child history

To see how much history has accumulated for ordinary `task` delegations, run
the following command from the repository root. Supply the path to the
Gateway's SQLite checkpoint database and the thread ID.

```bash
uv run --no-sync --project backend python backend/scripts/subagent_history_inventory.py \
  --db /path/to/deerflow.db --thread-id YOUR_THREAD_ID
```

The command opens the database in read-only mode. For a database in WAL mode,
SQLite may create `-wal` and `-shm` sidecar files in the database directory.
If the directory is read-only, both sidecar files must already exist and be
readable. See the [SQLite WAL documentation](https://sqlite.org/wal.html#read_only_databases).

The JSON report lists each child namespace in the thread with the available
execution and parent run IDs.
A namespace with only writes or conflicting execution metadata still appears
with its counts and a null execution ID. Both counts measure logical rows at
the same instant, even if another delegation commits during the read.

`unknown / retained` means the database has no conclusive record that the
execution's checkpoint writer has finished. A completed or timed-out task can
therefore still have this status. The inventory leaves the history in place.

### Checkpoint resource ownership

All native subagents share one persistent event loop. The Gateway installs the
optional child saver inside the parent saver's lifetime. Capture that runtime
before dispatch and replace the inherited saver in a copied runnable config;
LangGraph's inherited reference takes precedence over a compile-time saver.
Identify strict-msgpack serializer clones by their underlying connection,
because a clone can share its original saver's connection and lock.

Extend the ambient checkpoint namespace with the server execution ID and retain
its parent map. Keep checkpoint coordinates out of the explicit child invocation
config, which can reset the namespace on newer LangGraph versions. Drain complete
child execution and cleanup before closing the saver or stopping its owner loop.
Delta schema normalization can copy middleware; audit both global authorization
and subagent tool restrictions on the final instances before creating the graph.

## Delegation behavior

Web chats accept direct model choices such as “ask MODEL to handle this”, “use MODEL for this turn”, and “from now on use MODEL”; Chinese equivalents are supported too. A child choice leaves the main model unchanged, a one-turn choice leaves defaults unchanged, and a conversation choice uses the existing browser-local thread override without changing account preferences. Choices resolve against available configurations and optional `models[].aliases`; ambiguous names or scopes show a selection card before execution, while delegation still requires enabled subagents (Ultra mode).

If you use Steer while sub-agents are running, the original task cards keep showing progress while the run is active, including after reconnecting. The cards stay above your Steer message, even when tasks finish out of order. If a result cannot yet be matched to a task, its title stays visible. **Loading...** appears beside the title only while the chat fetches earlier messages. The cards keep the final status and any reported token usage when you reopen the chat.

When a task starts after approval, its card stays at the original request. The status and expanded steps follow the run that executes the task. If the same message also calls another tool, loading older history keeps that tool’s output with its call.

Each task card uses the dispatching message ID and tool call ID to match live progress and load saved steps from the execution run. You can expand a later task while older messages are still loading, even if both tasks used the same call ID.

For older steps without a dispatch ID, the card waits for the complete history and checks that only one task in the execution run used the call ID. If the steps remain ambiguous, the card shows **Step history unavailable** and keeps the confirmed status, result and token usage.

When a sub-agent ends with `return_direct=True` tools, including tools contributed by extension middleware, their outputs are returned in tool-call order. A failed tool marks the task as failed while preserving the batch outputs. That includes a failure the tool reports in structured form, such as an HTTP error, but not text that merely begins with `Error:`. This also applies when the tools finish on the last turn that `max_turns` allows: their outputs are the complete answer, so no `turn_capped` stop reason is recorded. If a follow-up instruction or a middleware asks for another model call that no turn is left for, the outputs are returned and `turn_capped` is recorded.

After its stream closes, a cancelled sub-agent keeps its execution slot until
sandbox cleanup and extension task-stop notifications finish under their existing
error and timeout policies. Repeated cancellation does not abandon this cleanup.
Task-stop reports an interrupted execution as aborted, preserving any completed,
failed or timed-out outcome already published before cancellation.

The worker saves sub-agent step history separately from the live stream. It
retries a batch only when the store confirms that no event was committed, such
as after a transient database error before commit or a successful JSONL rollback.
After three consecutive failed attempts, an uncertain write, or cancellation by
the store, the worker releases the buffer and stops saving sub-agent events for
that run. Live events and task results still reach the caller, but reloading
the run can show an incomplete history. The `subagent history incomplete` log
lists the unconfirmed and skipped event counts and a sample of affected task IDs.
Unconfirmed events may already be in the store.

Ordinary `task` calls accept `context_mode="isolated"` (default) or
`context_mode="snapshot"`. Isolated tasks receive their delegated prompt as
before. Snapshot tasks also receive the parent's retained conversation and
compaction summary, captured at dispatch as historical background. This helps
handoffs that depend on earlier requirements or failed approaches, at the cost
of additional input tokens. Retained text, tool-call descriptions/results, and
JSON-serializable media input blocks are carried over. Binary or otherwise
unserializable media blocks become an explicit omission notice; surrounding
conversation remains available. Parent system prompts, hidden framework
messages (such as injected memory and todo reminders), reasoning blocks, tool
execution metadata, and pending tool calls are excluded. Tool-call descriptions
require a retained matching result, including calls alongside the current task.
Valid hidden user clarification responses remain part of the conversation. The child
keeps its own role, model, tools, and skill restrictions. Parent tool records
cannot satisfy child execution checks. Parent and child histories evolve
independently afterward. The same skill-file isolation and workspace-sharing
rules apply in both modes.
Snapshot mode does not restore already-compacted messages or promise prompt
cache reuse. Durable `batch_task` items still require self-contained prompts.

Native document blocks are retained in snapshots. Their textual content, titles,
and context use the same reserved-tag and input-boundary neutralization as other
historical text; encoded media and URL sources are preserved without decoding.

For a manual, synthetic comparison of complete handoffs and snapshots, see the
[context snapshot evaluation](../../backend/scripts/benchmark/context_snapshot/README.md).

Custom Agents support an optional Unicode display name, including Chinese and
emoji. Open an agent's **Agent settings → Display name** to set it (up to 100
Unicode code points), or leave it blank to show the existing identifier. Control
characters and bidirectional formatting controls are rejected; ordinary multilingual
text and emoji are supported. Invisible-only names and invisible formatting
characters such as zero-width spaces are rejected. Invalid display names in
older or hand-edited storage fall back to the agent identifier when read;
a warning identifies the affected agent.
Re-bootstrapping preserves valid display names. The gallery,
chat header, and welcome page use this label; URLs and API calls continue to use
the stable English `name`. API callers can pass `display_name` to agent creation
or update requests; an omitted update preserves it and `null` clears it. The
same optional field is supported in the agent's `config.yaml`.

The new-Agent page confirms creation only after the latest `setup_agent` call
succeeds and the persisted Agent can be read back. A tool failure or an
unconfirmed write keeps the draft visible and restores **Save agent** so the
operation can be retried instead of reporting a false success. Read-back results
from a superseded Save attempt cannot change a newer attempt or its feedback.

Saving an unrelated Agent setting preserves its existing thinking and reasoning
defaults, including while the model catalog is loading, unavailable, or missing
the configured model. Explicit reasoning edits are saved independently; choosing
a different known model clears defaults that the new model cannot support.
Saving a model switch waits until the selected model is available; unrelated
edits remain saveable without the catalog. Incompatible saved reasoning values
are shown explicitly so they can be replaced with Inherit or a supported value.

Regular and custom Agent chats first use the model you chose for the
conversation if it is still available. Next they try your saved account model
(or your saved browser choice when authentication is disabled). If neither
is available, a regular chat uses the first available model. A custom Agent
chat waits for the Agent's configuration and uses its model if available,
then falls back to the first available model. Automatic choices do not change
your saved preference or carry over when you switch chats.

In a custom Agent chat, the composer waits for the model catalog before
starting a run. If the catalog is empty or fails to load, the composer keeps
your draft and waits for a model before sending a message or starting a new
goal. In an existing chat you can still use `/goal`, `/goal clear` and
`/context compact` without attachments.

If a model requires or does not support thinking, the composer adapts the
mode for that model. Returning to a compatible model restores your preferred
mode, including when you switch chats from the sidebar.

In web chats, an Agent's thinking and effort settings take precedence over the
mode preset. A dispatch-only Agent can turn thinking off and still delegate in
Ultra. If you switch to a model that requires thinking, it runs with thinking
enabled. A model configured with `on_disable_request: reject` still rejects
an explicit API request to disable it. An effort you pick in one chat stays
with that chat when you change the effort in another. Choosing a mode or
model in the same chat resets its effort choice. So does switching to a
fallback when its model disappears from the catalog. Explicit API settings
take precedence over Agent defaults.

Custom Agents migrated to `agent_storage.backend: db` remain editable through
Agent settings and `update_agent` while the importer retains their old files
for rollback. See [Agent Storage](../../backend/docs/CONFIGURATION.md#agent-storage)
for the migration procedure.

Custom Agents can also be moved between DeerFlow users or deployments from the
Agents gallery. **Export Agent** downloads a versioned
`*.deerflow-agent.json` package containing the portable definition and
`SOUL.md`; **Import Agent** validates that package and lets the receiving user
choose a local name. Invalid packages show validation messages so you can correct
the package and retry. Imports never overwrite an existing agent. Packages carry
model, tool/MCP, skill, knowledge, sub-agent, reasoning, and memory-policy
settings, but deliberately exclude memory contents, conversations, credentials,
and operator-owned GitHub bindings.

Sub-agents are an optimization, not the default response to a complex request.

After Stop interrupts a delegated task before it returns a reply, the next user
turn marks that earlier task as cancelled in the agent's durable context so it
can retry. Existing replies are preserved. Older replies without status metadata
may still appear in progress; their outcome is not inferred from their text.
The durable delegation ledger distinguishes calls by run, provider tool-call
ID and the response that issued them, so a later user turn, or a later response
in the same run, can reuse an ID without replacing earlier work or escaping the
per-run delegation cap. A `task` call that needs approval keeps its ledger entry
across the pause: the approved call records its result there, and a rejected or
denied call is recorded as cancelled.

After summarization, the lead can still see an excerpt of a completed task
whose original tool message has left the conversation window. The ledger
reserves space for its usual entries, status guidance and acceptance gaps
first. Eligible tasks then share the remaining 6,000-character budget, with
up to 400 characters from the start of each saved brief. These excerpts
are sub-agent reports and may omit details. Check the original source
before relying on a claim.

The lead agent can spawn sub-agents on the fly — each with its own scoped context, tools, and termination conditions — when delegation has clear net benefit from real parallel latency, specialist capability, or context isolation. It keeps interdependent scopes and overlapping side effects out of parallel dispatch; a bounded sequential chain can still run in one sub-agent when specialist or context-isolation benefit clearly wins. The lead uses the fewest useful sub-agents and re-evaluates later batches instead of fanning out solely because a task is large or multi-step. Sub-agents report back structured results, and the lead agent verifies and synthesizes them into a coherent output. Deterministic tool receipts cover both direct tool messages and state-updating `Command` results such as delegated `task` responses; when the receipt ledger reaches its context budget, it retains the newest actions and their original receipt IDs. Operators can disable this provenance layer with `verification.receipts_enabled: false`. Their configured skills are resolved from the same user-scoped catalog as the lead agent, so user-owned custom skills remain available without exposing another user's version. An unset sub-agent `skills` list inherits the lead agent's `available_skills`, an empty list (`[]`) disables skills for that sub-agent, and an explicit non-empty list applies independently of the lead agent's skill list while still enforcing the caller's skill authorization. Their allowed skill files are available to their tools, including shell commands where enabled.

A `task` sub-agent can reuse the lead's sandbox when their effective skill
views match. A restricted sub-agent that needs its own skill view initializes
it on its first sandbox tool call. This requires a provider that can isolate
skill files and share the thread's workspace, uploads, and outputs across
sandboxes. Local file-tool sandboxes and AIO with shared thread mounts support
separate views. Copy-based providers such as OpenSandbox, Boxd, E2B, and veFaaS
return a sandbox tool error when a separate view is required.

On these copy-based providers, a live `task` can share the lead's sandbox when
both agents use the default shared skill catalog and the lead has an explicit
`skills` list that produces the same effective view as the restricted
sub-agent. For example, if the child has `skills: ["data-analysis"]`, set the
lead Agent's `skills` to `["data-analysis"]` too. The default unrestricted lead
leaves its skill view unverified for reuse, even when the installed files happen
to match.

A `task` resumed from a checkpoint can share the lead's sandbox when the
provider confirms that it still has the recorded skill projection revision.
The task pins that revision through execution and sandbox cleanup. If the
revision is missing or cannot be verified, the sub-agent needs a separate
skill view.

Durable `batch_task` items follow the same matching-view rule on OpenSandbox,
although they run after the lead's run has ended. `batch_task` records the
lead's view and the thread skill projection revision it was published as.
Before an item starts, its worker checks that the thread still shows that
revision with exactly the lead's recorded skills, all of which the item may
use, that none of them was disabled or removed since, and that the sandbox holds a copy of that revision. If so, the
worker pins the revision for the item's run and the item shares the lead's
sandbox.

While a pin is held, the thread's skill view does not change. A run of an
Agent with the same `skills` list keeps using the pinned view: a skill
installed, edited, or enabled meanwhile reaches the sandbox after the batch's
items finish, although that run's prompt may already list the change. A run
with a different `skills` list, or with none, fails with an error that names
the batch; retry after its items finish, or cancel the batch. So does any run
once one of the pinned skills was disabled or removed. A running item is
cancelled when one of its skills is disabled or removed,
or when its worker cannot renew the pin before it expires. An item keeps its pin
until its run and the sandbox cleanup after it have ended, also when it was
cancelled or timed out. A worker that dies leaves its pin to expire after two batch lease periods
(`subagent_batches.lease_seconds`).

When the recorded view is missing or no longer current, the item gets a
separate skill view, which needs a provider with shared thread storage. On
OpenSandbox, and on every other provider without shared thread storage, such
as Boxd, E2B, or veFaaS, that item fails at its first sandbox tool call; only
OpenSandbox pins views so far. Providers with shared thread storage give batch
items their own view, as before.

Embedded hosts that inject request-scoped `skill_storage` into
`assemble_lead_agent()` need a provider with shared thread storage for restricted
sub-agents, even with matching explicit lists. A provider with shared thread
storage is also required for agents with different skill views.

Their internal AI and tool messages stay scoped to the delegated graph instead of entering the parent chat stream. Reloaded thread history enforces the same boundary: callback-captured sub-agent AI responses remain available in run-event diagnostics but are excluded from the parent transcript, while the parent `task` result remains attached to its subtask card. Long-running sub-agents compact older history when summarization is enabled and re-inject the summary as guarded, hidden durable context before continuing, so recent assistant/tool activity remains grounded in the task. Their system instructions, including the role and report contract, survive compaction; if only those instructions and the current request would be summarized, compaction is skipped. Provider/model request failures are reported as failed sub-agent tasks rather than successful results, so the lead agent and Web UI can react to them correctly. Concurrent parent runs also receive independent server-side sub-agent execution IDs, so a provider that reuses a tool-call ID cannot make one run poll, cancel, or clean up another run's background task. Collapsed sub-agent cards show the effective model and, when the provider returns usage metadata, a cumulative token total that updates after each completed sub-agent LLM call and persists after a reload. When token usage tracking is enabled, completed sub-agent usage is attributed back to the dispatching step from that run's terminal tool-message metadata rather than a process-global provider-ID cache.

When expanded sub-agent cards load persisted steps, delayed history responses
fill missing timeline entries without replacing complete steps already received
from the live stream with truncated previews.

Sub-agent cards keep unrecognized structured task statuses in progress. Accompanying
result text does not turn an unknown status into success or failure.

With token tracking enabled, the parent run's `llm_call_count` includes each
completed model call by a `task` sub-agent, even when the provider omits token
usage. If usage is still missing when the task ends, the parent increments
`missing_usage_calls` for that model and the run's cost stays unknown.
An explicit zero counts as a call without marking usage as missing.

The parent retains completed calls even if the sub-agent is cancelled or
times out before its next progress update. The parent counts each call and
its tokens once, even if the final report repeats a progress snapshot.

For `tests_passed:go test ./...`, packages marked `[no test files]` or `[no tests to run]` do not veto a passing summary from another package. Runs with only zero-test package summaries remain `UNVERIFIED`; failures still take precedence. Under `-v`, a record whose per-case lines are all `--- SKIP` also remains `UNVERIFIED`: Go exits 0 and prints the same `ok` banner, so nothing ran to pass. Non-verbose output cannot separate an all-skipped package from a passing one and stays trusted as recorded. This checks recorded execution evidence, not claim correctness.

For `tests_passed:cargo test`, a complete passing target summary can coexist with
empty unit, integration or documentation targets. Complete zero-pass successful
summaries do not veto that sibling evidence. All-empty or all-ignored runs and
bare `test result: ok` banners remain `UNVERIFIED`; incomplete zero-test summaries
are kept as vetoes, and failures still take precedence.

For `tests_passed:python -m unittest`, a complete `Ran N tests in ...s` / `OK`
summary must include at least one ordinary passing test. Skips and expected
failures do not count as passes. Successful runs with all-skipped,
all-expected-failure, empty or incomplete summaries remain `UNVERIFIED`;
nonzero exits, failures and unexpected successes still take precedence.

For `tests_passed:node --test`, complete TAP or spec counter summaries must
contain an actual pass and no failed or cancelled tests. Individual TAP `ok`
points do not prove the run passed. Empty, all-skipped, all-todo, incomplete or
inconsistent summaries remain `UNVERIFIED`; execution and shell-provenance
checks still apply. Summary detection uses the complete recorded tool output
before retaining a bounded diagnostic tail, so later TODO stacks or warnings
do not erase the test evidence. Complete, consistent Node counters take
precedence over incidental log text such as `12 passed` or `2 errors`;
independently shaped summaries from other runners still contribute evidence.
Pytest sibling summaries retain warning counts and the optional human-readable
duration suffix printed for runs lasting at least a minute, such as `(0:01:05)`.

`tests_passed` evidence pairs each command with its own result, even when a
provider reuses a tool-call id in a later response. Each run stays a separate
entry in execution order, so a later failing run is decisive and an earlier
run's output is never credited to another command.

When the sandbox supplies a numeric process exit code, `tests_passed` evidence
uses it before interpreting output such as `Exit Code: 7`. A passing process
that prints this text therefore retains its successful execution status. Older
checkpoints and providers that return plain strings keep the existing trailing
exit-marker fallback. A zero exit code still requires a passing test summary;
failed summaries are rejected, and missing or zero-test summaries remain
`UNVERIFIED`.

For Maven and Gradle test acceptance, a `BUILD SUCCESS` / `BUILD SUCCESSFUL`
banner alone remains `UNVERIFIED`: builds can succeed without running tests.
Complete `Tests run: N, Failures: F, Errors: E, Skipped: S` or `N tests completed`
summaries establish a hold only when at least one test ran without a reported
failure. Zero-test or all-skipped modules do not supply positive evidence;
failures in any module take precedence over passing counts.

For file acceptance criteria, an empty regular file in the shared workspace can satisfy `file:<path> exists` and `file_written:<path>`, including on remote sandboxes. It fails `file:<path> non-empty` with a deterministic empty-file result. On the local sandbox, every file criterion that reaches path resolution authorizes `sandbox:execute` before resolving the path or probing metadata; a revoked permission returns `UNVERIFIED` without revealing whether the file exists or how large it is. The `task` and `batch_task` entry points make this admission decision on the event loop that owns the run, so authorization providers that must be constructed on a running loop keep working; the offloaded checklist carries the decision instead of reconstructing the provider in its worker.

To require CSV header columns, set a `task` or `batch_task` item's criterion to
`file:../outputs/report.csv csv-columns:["id","name"]`. The JSON array must contain
unique, nonempty, UTF-8-encodable column names. Names match exactly (case and
whitespace included), in any order; extra columns are allowed. Checks read only a bounded prefix and parse
the first comma-separated logical record, supporting double-quoted fields, doubled
quotes, embedded newlines, and an optional UTF-8 BOM. Data rows are not validated.
Empty files, missing required columns, malformed or invalid UTF-8 headers, and
empty or duplicate header names return `does not hold`. Headers over **50,000 bytes**, incomplete reads,
invalid criteria, unavailable workspace access, or exhausted read budgets return
`UNVERIFIED`. A large file can satisfy the check when its complete header fits the
budget. A definite syntax error within that header remains a checked negative
regardless of later data rows; truncated quoting remains `UNVERIFIED`.
Reads use the same authorized, scoped transport as JSON checks below:
50,001 bytes maximum; remote reads have a 5-second command timeout (10 seconds for
the provider call). Local reads and parsing share a cooperative 5-second deadline;
remote parsing has its own 5-second deadline starting after the read returns.
These checks do not interrupt an in-progress filesystem or parser call. Concurrent
writes are not an atomic snapshot. This does not validate data types, row counts,
or business meaning.

To request JSON syntax validation, explicitly set a `task` or `batch_task` item's
`acceptance_criteria` to `["file:../outputs/report.json json-valid"]`. Checks cover only
complete UTF-8 JSON files within the shared workspace, up to **50,000 bytes**.
Valid syntax returns `holds`; empty files, syntax errors, non-UTF-8 content, or
`NaN`/`Infinity` return `does not hold`. Oversize files, incomplete reads, out-of-scope
paths, or parser resource limits return `UNVERIFIED`.
Reads are capped at 50,001 bytes to detect oversize content. Remote results are checked
for a completion marker, the read exit code, and the probed size. Remote providers lacking
the required probe tools leave the result unverified rather than falling back to full-content
reads. Concurrent writes of the same size do not yield an atomic snapshot.
Local checks recheck sandbox authorization before reading content; revoked permissions return
`UNVERIFIED` without revealing existence.
Remote probes report missing files only with a searchable ancestor and in-scope canonical path;
inaccessible directories remain `UNVERIFIED`. UTF-8 BOMs are rejected. Top-level scalars,
duplicate keys, and syntactically valid large numbers can pass, without validating schemas,
fields, or business semantics. Other file criteria keep their syntax and scope, and `.json` files are not
checked automatically. This criterion standardizes verdicts, path boundaries, and read limits
instead of requiring ad hoc bash/Python checks, and makes insufficient evidence explicit.
Execution completion status and automatic retry policy are unchanged.

For an object whose required fields are known, use
`file:../outputs/grading.json json-keys:["summary","expectations"]` with either
`task` or `batch_task`. Names are case-sensitive, literal top-level keys. Extra keys
and values such as `null` are allowed. Missing keys and non-object roots return
`does not hold`. The list must be a nonempty JSON array of unique, nonempty
strings. An invalid list is `UNVERIFIED`. The same complete-read, authorization,
and size limits apply. The verdict does not validate values or change execution status.

Use `file:../outputs/report.md markdown-headings:["Executive Summary","Risks"]`
with `task` or `batch_task` to require headings in a Markdown deliverable. Supply a
nonempty JSON array of unique, nonempty strings. The check matches ATX headings
with one to six `#` markers, up to three leading spaces, and a space or tab
after the markers. It trims surrounding spaces, tabs, and optional closing
markers. Matching is case-sensitive and includes literal inline
Markdown. Headings can appear in any order and use levels one through six.
The scan skips opening YAML frontmatter, fenced code blocks (including fences
inside lists), and HTML blocks such as comments. Setext headings and section
body text are outside the check's scope.

The file must be valid UTF-8, may include a BOM, and must be read completely
within 50,000 bytes. Missing files, invalid UTF-8, or missing headings return
`does not hold`. Invalid lists, unauthorized paths, oversize files, and
incomplete reads return `UNVERIFIED`. Reaching the Markdown parser's nesting
limit also leaves headings `UNVERIFIED`. The verdict leaves the execution status intact.

Content-less sub-agent final messages report `No response generated` instead of the literal text `None`. A content-less provider-error fallback reports its structured error detail when available.

An ordinary `task` also receives a defensive snapshot of the dispatching run's current uploads. This lets eligible sub-agents use `list_uploaded_files` to find earlier-turn files without returning same-turn attachments as historical. Delayed or recovered `batch_task` workers leave this tool disabled because they have no valid turn-local upload boundary.

Embedded Python uploads use the same captured content for the saved document and its Markdown conversion, even if the caller's source changes during upload. Converted Markdown receives a free filename with a numeric suffix on collision, preserving user-authored Markdown and companions from earlier uploads. The upload response reports the actual companion filename.

历史上传发现支持稳定续页：`list_uploaded_files` 默认每页 20 项、最多 100 项，
将返回的 `next_cursor` 作为下一次调用的 `cursor`，保留相同过滤条件，直到末页不再
返回游标。目录元数据或调用上下文变化时会明确要求重新枚举；详情见
[文件上传文档](../../backend/docs/FILE_UPLOAD.md)。

Native subagent hard timeouts publish `TIMED_OUT` at the execution deadline while cleanup continues under supervision. Durable batch workers wait up to 60 seconds for cleanup before recording the published outcome and applying the configured retry policy. Unfinished executions retain capacity and sandbox leases until teardown finishes; keep work idempotent because retries may overlap late cleanup.

Durable `batch_task` workers use one app-owned plugin snapshot for tool assembly and execution. Recovered tasks adopt the new worker's plugin snapshot after a Gateway restart; plugin objects are never stored in durable task records.

Batch items can declare `depends_on` using other keys in the same batch. Ready
items run without waiting for unrelated work; waiting items consume no execution
slot. For a user-requested summary or delivery after background work, the optional
`continuation` argument registers one lead-Agent follow-up. The existing Goal
keeps ownership when active. See [batch dependencies and follow-up](../../backend/docs/BATCH_CONTINUATION.md)
for authorization, cancellation, recovery and result semantics.

Upgrade all batch workers before enabling `subagent_batches.recovery_policy: conservative`,
then restart the Gateway. Each new batch retains the policy in effect at submission.
If a worker stops after dispatch and before recording the result, the item becomes
**Outcome unknown**. A timeout after dispatch has the same effect. The worker
leaves the item unresolved and the UI hides the retry action because the external operation
may already have succeeded. Dependents and the requested follow-up wait. Independent
items can continue, recorded results stay available, and known execution failures
can be retried explicitly. Recovery has been verified with one Gateway and SQLite.
Open **Review result** to see the stored error details and attempt ID, when available,
and use them to investigate whether the external operation took effect.
See the [recovery contract](../../backend/docs/BATCH_CONTINUATION.md#conservative-recovery-opt-in)
for cancellation, migration and how to investigate an unknown outcome.

After an ordinary source run failure, including at the step limit, accepted
batch items continue. The Gateway suppresses pending or dispatching automatic
follow-ups and stops any run those follow-ups already launched.

On source run interruption, user rollback, or a token or loop hard stop, the
Gateway cancels batches with a pending or dispatching automatic follow-up. Each
cancellation is attempted independently. Use the batch panel to stop batches
submitted without a follow-up.

Ordinary `task` delegation and explicit durable `batch_task` execution share the startup-scoped `subagent_runtime` process capacity. Batch mode keeps large independent item sets in SQL with separate total, live, and running limits, restart recovery, bounded results, and a thread-scoped Web UI panel. The panel pages through bounded previews on demand and opens a selected item’s stored report and captured evidence for review. Citations open the matching saved excerpt without contacting the provider, and an open result refreshes until the item finishes and when the item list observes a later retry. Closed result dialogs do not fetch full details. Bulk stored results remain available through the owner-scoped JSONL export, while internal execution and authorization context never enters owner-facing responses. If the batch worker is later stopped or disabled, threads with persisted batches retain read-only item inspection and JSONL export; execution controls remain disabled until the worker is running again. See `config.example.yaml` and [the implementation contract](../../docs/plans/2026-08-24-subagent-batch-capacity-implementation.md) for limits and recovery semantics.

When the items of a batch differ only by a number, such as chunk files `chunk-1.csv` to `chunk-M.csv`, the lead passes `item_template`: one `prompt`, an optional `key` (default `item-{n}`) and optional `acceptance_criteria`, each with `{n}` where the item number goes, plus `count` and an optional `first` (default 1). `batch_task` builds the items in code before submission, so the tool call has the same size for any count and the model does not write out a long list, which its output limit would cut short. The built items are submitted, stored and shown exactly like listed ones. Before any item is built, `count` is checked against `max_items_per_batch`; the item with the highest number is built first, and `count` times its size (key, prompt and criteria) must stay within 10,000,000 characters, about 100 characters per item at the 100,000-item ceiling. Longer shared instructions go in a file the prompt names, or the work is split into several batches. `first` is at most 1,000,000,000, and the template's criteria have the same 20 × 500 character bound as `task`, checked again after `{n}` is replaced. The build runs off the event loop. Only the literal `{n}` is replaced, and template items carry no `depends_on`.

Each model response can create a batch even when the provider reuses a tool-call
ID. A new batch's submission receipt counts its items as pending.
Replaying the same call with the same request returns the stored batch ID
and status. Replaying it with different work returns a submission conflict.

Before upgrading, pause new submissions, let in-flight submissions finish, and
check any missing receipts in the thread's batch list. Switch all Gateway or SDK
processes submitting to the same database to the new version before resuming
submissions. Existing batches remain available by their
original IDs. A call that matches an older batch's tool-call ID on the same
thread may return a conflict because the old record cannot identify the model
response that submitted it. Check the existing batch before retrying. To submit
new work when an old ID keeps conflicting, start a new thread.

Queued requests finish removing their queue entry and returning any transferred
slot before cancellation propagates. The cleanup waits for the capacity lock
without its own deadline. Cancellation during timeout cleanup takes precedence
over the queue timeout.

Embedded hosts should isolate thread history and storage for unrelated callers.
Batch controls and result readers use the storage owner and thread. An anonymous
caller and a user named `default` share that storage bucket, but workers preserve
the execution identity separately for tool selection, retries and file checks.
Automatic follow-up and account verification require a named caller. See
[batch ownership and recovery](../../backend/docs/BATCH_CONTINUATION.md#authority-cancellation-and-recovery).

While durable batch tools are available, a later owner turn can explicitly inspect selected results with `read_batch_result(batch_id, position=0, offset=0, max_chars=4000)`. The reader is restricted to the current user and thread, including in explicitly bound SDK graphs. It returns one window of a JSON document containing the stored report, execution/error state and separate acceptance criteria/verdict, without starting or waiting for work. Concatenate `content` windows before parsing: pass `next_offset` and the returned `revision` as `expected_revision` until `next_offset` is null. A changed item returns `restart_required`; discard prior windows and start at zero. Use `next_position` for a selected next item within `batch_status.total_items`. The maximum window is 8,192 characters; metadata shares the window budget, and JSON response framing adds overhead. `result_truncated` means storage already capped the report; continuation cannot recover discarded content. A succeeded item is not an accepted task, and unchecked criteria remain UNVERIFIED. No automatic result ingestion, waiting loop or UI change is added.

The complete escaped response also fits within 10,000 characters and the bound host's positive `tool_output` externalization/fallback limits, so normal budgeting preserves continuation JSON. Smaller limits can shorten a window; `budget_too_small` means the operator must raise the budget instead of retrying a zero-length page. Limits too small even for that error envelope cannot provide a usable structured response. Explicit SDK graphs with a custom output-budget middleware should supply the same `AppConfig` through `SubagentRuntime`; default graphs use default reader limits.

Offline acceptance: `cd backend && PYTHONPATH=. uv run --locked pytest tests/test_batch_result_reader.py -k 'real_submission_worker or sdk_factory_graph' -q`. This exercises real submission, deterministic worker completion, database reopen and registered graph consumption; external model execution is replaced by a fake model/executor.

Durable knowledge-research results also export nullable `result_artifact.knowledge_sources` snapshots. Each retained source pairs a citation ID in the stored report with the exact excerpt captured by `knowledge_search` or a delegated `task`, plus its RAGFlow dataset/document/chunk locator and pages. The existing authenticated `GET /api/threads/{thread_id}/subagent-batches/{batch_id}/results.jsonl` remains the entry point: find a report's `#knowledge-<id>` link in that row's `sources` by `id` to inspect the evidence after a Gateway restart or provider change. Compact item queries do not include these snapshots; clickable citations are available in the selected result dialog, not batch previews.

Browser review keeps at most 100 sources, with 16,000 characters per excerpt and bounded identifiers/names. Sources excluded by these read limits increase the displayed omission count; the persisted snapshot and JSONL export retain their original contents.

Snapshots preserve whole excerpts, not freshly fetched provider content. They inherit the 100-source/1,000,000-text-character forwarding limits; the serialized snapshot has a separate character budget equal to `subagent_batches.max_result_chars`, in addition to the report's existing budget. `knowledge_sources.omitted_count` reports referenced records omitted by forwarding, snapshot projection checks or snapshot budgeting; malformed or unsupported producer artifacts filtered before candidate selection are not counted. Report truncation limits selection to complete citations in the stored text. Old/plain results have no snapshot (`null`); no historical evidence is reconstructed. Gateway startup adds a nullable JSON column through migration `0033_batch_result_artifact`. Back up the database before migrating; downgrading drops evidence snapshots while preserving report text. Cancelled, failed and stale attempts do not publish evidence, and explicit retries clear previous snapshots.

Explicitly enabled nested `task` delegation propagates omitted opaque source IDs in its captured artifact. Each outer report filters and deduplicates those IDs, and independently captured evidence can restore an omitted source. The durable snapshot publishes only the final count. Legacy task artifacts without omission IDs cannot reconstruct earlier forwarding losses; unknown prose citations are not treated as captured evidence.

During a graceful shutdown, the worker returns claimed items that have not attempted a durable dispatch or started execution to the queue without using a retry, provided it still owns their leases. Items with a dispatch attempt or started execution keep their attempts.

Under the default `retry` policy, if an item's final lease expires after exhausting the retry budget, the batch reaches a terminal state once all items are terminal: `failed` when none succeeded, or `completed` when at least one succeeded. The item remains `failed` in both cases so partial results stay visible.

Paused batches also reconcile expired attempts after a worker exits. Retryable items remain queued until you resume the batch. Under the default policy, exhausted attempts become failed and can be retried individually. Resuming a conservative batch preserves unknown outcomes.

Under the default `retry` policy, a provider outage or rate limit returns the item to
`pending` so another ready item can run. After the delay, it still needs a
free slot in `max_live_items`. An attempt counts toward `max_attempts` if a
tool ran, even if the tool raised an error after writing data. A call rejected
before execution leaves the attempt refundable.

Durable batches also pause automatically after three consecutive item attempts
end with a framework-classified provider-unavailable error (transient, busy, or
circuit-open). Quota and burst-rate failures do not trigger this pause, and a
successful item or another failure type resets the consecutive-failure count.
The batch response exposes `pause_reason`. Already-running items may finish,
but queued items stop being claimed; the pause survives Gateway restarts and
does not clear automatically when the provider recovers.

After confirming that the model endpoint works again, use the batch panel's
resume action or `POST /api/threads/{thread_id}/subagent-batches/{batch_id}/resume`.
Resuming clears the pause reason and failure count and permits queued items to
run again. It does not reset exhausted items: retry those individually through
the item retry action before or after resuming the batch.

Explicit item retries atomically check the item's failed status and the retry
generation observed during the request's repository read. If another request
retries that observed generation first, the stale request returns HTTP 409,
preserving the newer attempt and its result even if it has already failed again.

The retry POST carries no client-supplied generation or idempotency key. A delayed
or replayed POST whose first item read sees a subsequent failure can admit another
retry and return HTTP 200. Retrying an item in a paused batch still waits for
explicit resume. Cancelled batches retain their cancelled state.

Direct `create_deerflow_agent(...)` integrations can own the same boundary explicitly instead of relying on Gateway startup. Construct one `SubagentRuntime` and share it across every graph in that application; its `max_running`, ordinary per-run total, bound `task` tool, and optional durable-batch tools then use the same caller-owned snapshot and execution controller. A runtime with a batch repository owns a worker and must be started before graph construction and stopped during application shutdown:

```python
from deerflow.agents import RuntimeFeatures, create_deerflow_agent
from deerflow.subagents import SubagentRuntime

runtime = SubagentRuntime.from_app_config(app_config, batch_repository=batch_repository)
async with runtime:
    graph = create_deerflow_agent(
        model,
        features=RuntimeFeatures(subagent=True),
        subagent_runtime=runtime,
    )
    # Serve or invoke graph while the durable worker is running.
```

`SubagentRuntime.stop()` waits for its owned batch service to finish before propagating caller cancellation, including repeated cancellation. This drain has no timeout; repository operations and child cleanup must terminate. If service shutdown also fails or is cancelled, the first caller cancellation is preserved with the service failure as its cause.

Gateway run finalization also retains ownership through caller cancellation: it finishes terminal persistence, stream completion, and resource cleanup before propagating the interruption. Backend I/O must terminate or enforce its own timeout. Gateway shutdown includes workers still finalizing after their terminal status commits; an expired shutdown drain budget is logged and does not cancel their outstanding writes.

Cancelled, replaced, failed or hard-stopped executions stop their owned bash processes before releasing the sandbox lease on AIO and POSIX LocalSandbox, including ordinary `nohup` children. On AIO, cleanup first interrupts the cancelled command's process groups the way Ctrl-C does, so the shell skips the rest of a `;`, newline, loop, pipeline or subshell command; the persistent shell keeps its working directory and exports. If the running program ignores or handles that interrupt, the shell runs the next statement once cleanup has stopped the program. Background services from successful earlier turns remain running. Cleanup tracks inherited execution markers and process groups; it is not a security boundary against scripts deliberately escaping that ownership. Windows LocalSandbox and third-party providers retain their existing behavior.

Terminal cleanup releases the run journal and its message-sequence callback even when diagnostic logs retain a checkpoint-inspection traceback.

The factory still does not load YAML or create SQL infrastructure: the caller supplies the config snapshot, repository, and lifecycle. Because it accepts a caller-owned `system_prompt`, direct integrations also own any model-visible wording about those limits; the default middleware enforces the runtime limits regardless. The factory does not mount the Gateway owner-scoped HTTP routes or Web UI, so direct applications must expose their own result API/UI if they need those surfaces. For ordinary delegation only, `SubagentRuntime(...)` needs no asynchronous startup.

Administrators can add, edit, disable, and delete reusable worker definitions from **Settings → Subagents**. Built-in and `config.yaml` definitions remain visible there as read-only entries. The default Lead Agent can use every enabled runtime sub-agent; each page-created Custom Agent can instead allow all, none, or a selected set. That selection is enforced both in the model-visible directory and by the server-side `task` tool. Managed definitions are deployment-wide in this version and follow `agent_storage.backend`: atomic files for a local deployment or the shared application database for multiple instances.

When Gateway workers share file storage, concurrent managed-subagent creates for the same name preserve the winning definition and return one HTTP 201 and one HTTP 409. File-backed managed-subagent creation requires a filesystem supporting hard links; see [Agent Storage](../../backend/docs/CONFIGURATION.md#agent-storage).

Native workers support per-subagent `thinking_enabled` and `reasoning_effort` through YAML configuration and the managed-subagent API. Unconfigured workers keep the existing thinking-off request; the selected model's required-thinking policy, supported effort values and aliases still apply. These settings do not inherit the lead agent's thinking preferences.

For example, independent read-only research can run concurrently when the wall-clock savings outweigh duplicated discovery and synthesis cost, while a repository refactor with shared files and sequential test feedback remains with the lead agent. When `max_concurrent_subagents` is `1`, parallel and multi-batch routing guidance is disabled; delegation remains available only for material specialist or context-isolation benefit.

### Submit a batch from JSONL

Give exactly one of `items`, `item_template`, and `manifest`. An empty `items`
list counts as absent. When a thread already has one JSON record per independent,
read-only or idempotent task, the lead can submit the file in one call.

```python
batch_task(
    title="Extract paper methods and limitations",
    subagent_type="general-purpose",
    manifest={
        "source": "/mnt/user-data/uploads/papers.jsonl",
        "key_field": "paper_id",
        "instruction": "Extract the research method and limitations. Return a JSON object with method and limitations.",
    },
)
```

New manifest submissions require an enabled `LocalSandboxProvider` and
`sandbox:execute` permission at the time of the call. The Gateway checks its
current policy. Embedded SDK hosts, including callers of
`assemble_lead_agent(app_config=...)` and `get_available_tools(app_config=...)`,
use their supplied configuration for authorization and first-time local sandbox
initialization. For a new manifest submission, a known SDK sandbox provider
must be local even if another host in the same process has initialized a local
provider. An explicit local SDK configuration works without a process
`config.yaml`. Use a regular file on
the current thread's `/mnt/user-data/uploads/` or `/mnt/user-data/workspace/`
mount. A nested mount, such as a skill projection, is outside these sources.
The model sees only `items` and `item_template` when sandbox support is disabled,
a known non-local provider is configured, or the submitter does not declare
`accepts_manifest = True`.
The limits are 8 MiB per file, 16 KiB per line excluding the line ending, and the smaller of 5,000 records and
`max_items_per_batch`. Each expanded prompt is limited to 100,000 characters,
and item keys and prompts together share the 10,000,000-character expansion budget.

Use UTF-8 with LF or CRLF and an optional final line ending. Each line is a JSON
object. Its exact `key_field` value becomes the unique `item_key` and its line
order determines the zero-based `position`. IDs are strings of 1–128 characters
without NUL characters. Blank lines, invalid JSON, duplicate object keys, missing
or duplicate IDs, and any limit violation reject the entire file before any
items are queued. Each subagent receives the shared instruction and its own
record as task input. The task header represents the item key as a single-line
JSON string. Stored results and exports retain the exact key. Workers and manual
retries use the frozen task content.
Replaying the same dispatch returns its stored receipt even if the file changes
or disappears, sandbox access is revoked, or the deployment lowers its item limit.
A changed manifest descriptor or other submission parameters for the same dispatch cause a conflict.
A new dispatch reads the file again.

After the batch reaches a terminal state, download its existing
`results.jsonl` export from the batch panel or
`GET /api/threads/{thread_id}/subagent-batches/{batch_id}/results.jsonl`.
Keep a copy of the submitted JSONL for reconciliation if the source will change.
Join by the export's `item_key`. The stored `result` is report text, so check
execution status and validate the requested JSON fields in your script.

```python
import json

def rows(path):
    with open(path, encoding="utf-8") as file:
        yield from map(json.loads, file)

pending = {record["paper_id"]: record for record in rows("papers.jsonl")}
for item in rows("results.jsonl"):
    key = item["item_key"]
    record = pending.pop(key, None)
    if record is None:
        print(key, "unexpected or duplicate result")
        continue
    if item["status"] != "succeeded" or item["result_truncated"]:
        print(key, "incomplete", item["status"])
        continue
    try:
        report = json.loads(item["result"])
        if not isinstance(report, dict) or not {"method", "limitations"} <= report.keys():
            raise ValueError("missing report fields")
    except (TypeError, ValueError):
        print(key, "malformed report")
        continue
    print(record["paper_id"], report["method"], report["limitations"])
for key in pending:
    print(key, "missing from export")
```

## Tool restrictions

Subagent `tools` allowlists and `disallowed_tools` denylists apply to middleware-declared tools as well as inherited tools, even when global authorization is disabled. Denylists take precedence; an empty allowlist excludes all middleware declarations.

Framework-generated discovery helpers (`tool_search` and `describe_skill`) are
an exception to these name-level allowlists and denylists. Adding either name to
`disallowed_tools` does not remove the generated helper. Each helper's catalog
remains limited to admitted tools or skills.

Before creating the agent graph, a final check verifies the explicit tool list
and middleware declarations against the subagent's name policy. A tool added
after the earlier filtering passes stops the build if it violates that policy.
The error identifies whether the tool is listed in `disallowed_tools` or missing
from the `tools` allowlist, so the corresponding configuration can be corrected.
Discovery exemptions apply only to the actual framework-generated helper
instances; an ordinary tool with the same name still follows the name policy.

Middleware tool declarations follow LangChain's `Sequence` contract, including lists and tuples. Restricted subagents reject non-sequence containers such as sets and generators before consuming them; the default `disallowed_tools=["task"]` also counts as a restriction. Global authorization retains its existing list/tuple declaration requirement. Extensions remain trusted operator code; tool configuration is not an isolation boundary for extension code.
