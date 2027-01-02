# Native batch dependencies and follow-up

Optional fields extend the existing SQL-backed batch service. Omitting them keeps
independent batch execution. Items remain read-only or idempotent under the existing
retry/recovery policy.

## Conservative recovery (opt-in)

Set `subagent_batches.recovery_policy: conservative` and restart the Gateway to
apply conservative recovery to new batches. The default is `retry`. Admission
persists the host-selected policy with the batch; changing the configuration
later does not change existing batches, including after restart. This first
slice is verified on a single Gateway with SQLite.

Each claim persists a new `attempt_id` bound to its existing item, parent batch,
thread/run and owner. Before launching the native child, the worker commits
`dispatch_started_at` under that claim's lease, then revalidates ownership and
cancellation after the commit acknowledgement. A cancelled or lost lease skips
launch while retaining the dispatch marker. Recovery distinguishes:

- No dispatch intent: the child was not launched through this path; expired
  claims may retry within the existing limit.
- Dispatch intent with no recorded outcome: the item becomes `outcome_unknown`,
  retains its attempt identity, and cannot be automatically or manually retried.
  The external operation may already have succeeded. Even a crash immediately
  after intent commits, before launch, is conservatively unknown.
- Recorded completion: retain the result and attempt; do not execute it again.

An execution timeout or lost execution/result acknowledgement after dispatch
also becomes unknown. A recorded failed execution is terminal under this policy,
without an automatic retry; the existing explicit retry remains available for
known failures. Proven admission rejection may requeue because execution did
not start. The default retry policy keeps its existing behavior.

Unknown items use no execution slot. Independent items may finish, but dependent
items remain waiting and the batch cannot trigger its requested follow-up.
The browser labels unknown outcomes and retains report inspection and export.
Pause/resume never clears uncertainty. Cancelling the batch stops pending work
and follow-up while retaining attempt evidence. A cancelled item with a
dispatch marker and no saved outcome reports that the outcome remains unknown,
even before the next recovery poll. The external operation may already have
taken effect. This slice provides no reconciliation or unknown retry operation.
Inspect the external system before arranging further work.

Migration `0069_batch_recovery` follows `0068_coordination_parent_thread` and adds
nullable policy, attempt and dispatch fields; legacy batches retain `retry`.
Stop batch workers during the metadata upgrade and upgrade all workers before
enabling this policy. Downgrade is refused while conservative work or unknown
outcomes remain outstanding. On SQLite and PostgreSQL, a refusal rolls back
the entire online Alembic command, including any earlier table drops and
version updates in that command. For example, a refused downgrade from
`0070_group_shared_agents` to `0068_coordination_parent_thread` preserves group
memberships, agent shares and the original version. A separate successful
downgrade to `0069_batch_recovery` commits the removal of those tables.
Once those guards pass, `downgrade -1` from `0069_batch_recovery` returns to
`0068_coordination_parent_thread`, removing only recovery columns while preserving
upstream tables, reports, item retry generations and provider backoff, and the
coordination parent-thread metadata and indexes. Startup can safely upgrade that
single revision again.

There is no guarantee of exactly-once external effects: the regression
establishes that this crash recovery path does not repeat the write.

`tests/test_batch_gateway_crash_recovery.py` runs an offline scripted model and
fixed local tool through actual Gateway subprocesses and native batch execution.
It commits a record to a separate SQLite database, kills the Gateway before the
batch result commits, and reopens the same storage. It asserts one external
write, an unknown item, waiting dependents and no follow-up, including across a
second restart and a changed deployment policy. A committed-result control
verifies normal completion and one follow-up.

## Dependencies

Use `depends_on` to name prerequisite item keys in the same batch. Unknown keys,
self-references and cycles are rejected before saving. Dependent items consume no
worker slot until every prerequisite succeeds without a guardrail stop reason.
Retryable attempts keep dependents waiting; exhausted failures, cancellation or
terminal capped results fail unstarted descendants. Independent items continue.
When the Gateway records a final failure or a capped partial result, it fails
unstarted descendants in the same transaction. Retrying a failed prerequisite
alone leaves its descendants failed. Retry each blocked item you want to run.

Both kinds of pause record dependency failures immediately. The reason for
the pause determines when a requested follow-up can proceed.

- **User pause.** If all items are terminal, the batch can finish without a
  resume and the follow-up becomes eligible for the usual admission checks.
  Pending independent work keeps the batch paused.
- **Provider outage.** Even when all items are terminal, the batch stays paused
  and the follow-up waits. Resume after the provider recovers. If all items
  are terminal, resuming finalizes the batch and allows the admission checks.

**Paused batches after an upgrade.** This rule applies to failures recorded by
the updated Gateway. An older Gateway may have left A failed and its dependent
B pending. If you retry A before resuming, B can run as soon as A succeeds.

To keep B from starting automatically, resume the batch while A is still
failed. Resuming can also start independent work. Wait until a worker marks B
as failed, then retry A. Retry B separately when you want it to run.

Item prompts must name their input/output paths. Ordering does not certify factual
accuracy or make advisory acceptance mandatory. Use existing result readers; full
reports are not copied into every dependent's context.

## Requested follow-up

`continuation` describes remaining work the user already requested. The lead
performs that work in the original conversation through ordinary Run admission
after the batch results and the source Run's successful outcome are both saved.
Preserve the originating model selection, reasoning, limits and admitted
retrieval scope. Busy conversations wait. While a question is
unanswered the claim is kept until its lease expires, so the conversation is not
reread on every poll.

A stable idempotency key reconciles lost admission replies without another Run.
Pending claims rotate so busy conversations do not starve others. Manual item retries
hold an unadmitted follow-up but do not re-arm one already dispatched. Without a Goal,
a follow-up cannot request another automatic follow-up.

After an ordinary source Run failure, including at the step limit, accepted
batch items continue. The Gateway suppresses pending or dispatching follow-ups
and stops any Run admitted by those follow-ups, including after a lost launch
reply.

A source Run interruption, user rollback, or token or loop hard stop cancels
batches whose follow-up is pending or dispatching. A later cleanup or delivery
error preserves an existing hard stop. When a token or loop hard stop ends with
a provider fallback, the worker attempts to stop sandbox commands. If that
cleanup fails, the worker logs the failure and retains the provider error and
hard-stop reason. Use the batch's cancellation control to stop an ordinary
batch or cancel any eligible batch directly.

Workers check the saved Run state when claiming work, renewing leases and
leaving the execution queue. A saved interrupt or rollback stops linked
work immediately, even if the Run later pauses for input or ends in an error.
Pausing for input alone leaves the work runnable. A peer saves the first
cancellation action before taking over an expired lease, so recovery can
distinguish a user stop from an owner crash. Lease expiry alone leaves
accepted items runnable, including for scheduled Runs.

You can retry a failed item in a finished batch after its source stops.
The retry leaves the old follow-up cancelled. While the batch is still
active, a stopped source blocks retries so sibling items cannot restart.

Completed results and independent batches are preserved. Cancellation cannot undo writes
already in progress. Older rollbacks saved without a rollback action are
indistinguishable from ordinary errors.

An active Goal wakes only from its own `external_wait`, consuming one existing
continuation allowance, once even after recovery. Other blockers, no-progress limits
and hard stops remain effective. Goal replacement, clearing and thread deletion
suppress pending follow-ups. A failed, cancelled or hard-stopped source Run cannot
wake a Goal.

A batch wake-up starts a new Goal turn. If it ends with only a tool result,
the worker skips evaluation and spends no additional continuation allowance.
The Goal remains in `external_wait` so another completed batch for the same
Goal can wake it within the remaining budget. An assistant reply from before
the wait cannot satisfy this turn.

## Authority, cancellation and recovery

In an embedded host, an anonymous batch shares the `default` storage bucket
with the named `default` user. Workers preserve the submitting caller across
retries and restarts. Anonymous items can use shared tools and remain
anonymous for file checks. They skip personal tools and user-mapped stdio
servers. A graph that calls `run_once` keeps its own identity. Its Agent Server
identity and request authentication stay outside the claimed items and
follow-ups, even when the polling graph and the batch have the same owner.
Child tools use the batch's storage bucket even when the polling host
has a different user or embedded workspace. Named items retain the
worker's existing personal tool catalog selection. Follow-up callbacks
start without the poller's current user or embedded storage binding.
Use the batch's explicit owner for repository access.

Automatic follow-up and workers configured with `resolve_principal` require
a named caller. Such workers cannot run an anonymous item as `default`.
Batches saved before the anonymous marker was introduced keep their stored
owner. Drain pending work and upgrade all workers together before accepting
anonymous batches.

Each Gateway batch item rechecks its owner before tool discovery and again after
acquiring native execution capacity. This applies to the first attempt and to
recovery after a restart. Missing, disabled or reset accounts cannot start work.
A changed role rejects the old item; submit a new batch with current permissions.
Custom roles have no general ordering, so this rule prevents both stale privileges
after demotion and additional privileges after promotion. OAuth identity comes from
the current account; serialized authorization attributes are not restored.

Explicit local auth-disabled mode and unmapped trusted internal owners retain their
existing identity semantics. A deleted local account cannot become an unmapped
internal owner. These checks govern admission, not cancellation of already admitted
work. Standalone harness hosts with mutable accounts can supply the same
`resolve_principal` callback without importing the Gateway.

Follow-up needs a session-authorized Gateway AgentRuns capability or local auth-disabled
mode. Internal/PAT callers and unsupported embedded runtimes retain ordinary batches.
Persist only the original permission ceiling, account token version and auth source;
no cookie, API key or Python capability. Restore checks current account/permissions,
conversation ownership and incarnation. Private continuation data is not returned.

Batch cancellation revokes the existing SQL execution fence and stops an admitted
follow-up, including after a lost launch reply. HTTP and tool cancellation of a batch
with a follow-up also require `runs:cancel`. Trusted internal cleanup retains its existing
path. Claim ownership/expiry lives only in the existing execution-lease table.
Completed item results remain available. The Web panel discovers follow-up Runs
through existing observers; refresh never launches work. Chat Stop remains available.

## Upgrade and verification

Migration `0052_batch_continuation` adds dependency edges and nullable follow-up data,
status and Run ID. Existing rows need no backfill. Upgrade all batch workers before
using dependencies. Do not downgrade with opted-in work outstanding; downgrade drops
new metadata while retaining items and reports.

Focused regressions cover dependency/retry ordering, SQL claims and recovery,
permission revocation, admission races, Goal limits and page reconnection. PostgreSQL
coverage uses `TEST_POSTGRES_URI`; browser backend timing is simulated.

## Batch preview approval

With `preview_count`, creation inserts the prefix as `pending` and the
remainder as `held` in the same transaction. The existing SQL poll only
promotes `pending` items or claims `queued` items. Held rows consume no live
slots and stay at attempt zero across pauses, resumes and worker restarts.
Ordinary batch submissions keep their original fingerprints and behavior.
Changing the preview count on a replay conflicts with the original submission.

The thread owner can submit a preview from a session or a run started with a
personal access token (PAT). PAT scopes apply at run admission. Before any
sample can start, the Gateway checks the owner's `threads:read` and
`threads:write` permissions for Web review and resolution. The approval
endpoint requires the owner's interactive session with `threads:write` and
checks that every sample has execution status `succeeded`. Acceptance
verdicts remain available for the owner's review. Existing retry and
`outcome_unknown` rules apply to samples. Approval records its timestamp and
switches held rows to `pending` in one transaction, preserving the sample
rows and any existing pause. Repeated requests return the saved approval
while the batch remains uncancelled. Approval before readiness or after
cancellation returns HTTP 409. Cancellation and approval serialize on the
parent, using a writer transaction on SQLite. When cancellation commits first,
held items become cancelled with no execution attempt. If approval commits
first, cancellation applies the usual rules for work that may already have
been claimed.

Deletion cancels active preview batches under the thread's deletion
reservation before removing the thread metadata. It takes the same batch
locks as approval, so a committed deletion leaves no runnable or held work
from those previews. Approval checks the stored thread incarnation inside its
transaction. Recreating the same thread ID cannot release an earlier preview.
The Batches panel pages by creation time and batch ID, so recent submissions
cannot hide an older preview.

Migration `0074_batch_preview_approval` adds both nullable preview fields.
Apply the migration before starting updated workers. Older workers' claim
predicates also exclude `held`. Stop workers and pause submission before
downgrading. The migration refuses to remove preview metadata while any held
rows remain. Approve or cancel those batches first. A successful downgrade
removes the approval metadata and preserves item statuses, reports and usage.
