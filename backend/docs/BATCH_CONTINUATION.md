# Native batch dependencies and follow-up

Optional fields extend the existing SQL-backed batch service. Omitting them keeps
independent batch execution. Items remain read-only or idempotent under the existing
retry/recovery policy.

## Dependencies

Use `depends_on` to name prerequisite item keys in the same batch. Unknown keys,
self-references and cycles are rejected before saving. Dependent items consume no
worker slot until every prerequisite succeeds without a guardrail stop reason.
Retryable attempts keep dependents waiting; exhausted failures, cancellation or
terminal capped results fail unstarted descendants. Independent items continue.
When the Gateway records a final failure or a capped partial result, it fails
unstarted descendants in the same transaction. Retrying a failed prerequisite
alone leaves its descendants failed. Retry individual items or, once every
prerequisite succeeds without a stop reason, [resume ready dependents](#resume-ready-dependents)
one level at a time.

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
Items created before migration `0069` lack the marker required for bulk recovery.

Item prompts must name their input/output paths. Ordering does not certify factual
accuracy or make advisory acceptance mandatory. Use existing result readers; full
reports are not copied into every dependent's context.

### Resume ready dependents

After a prerequisite succeeds, the thread owner with write permission can
release its ready direct dependents in one request. Use the prerequisite's
item ID from the batch item list. No request body is needed.

```http
POST /api/threads/{thread_id}/subagent-batches/{batch_id}/items/{item_id}/resume-dependents
```

For example, B and D need A and C, and E needs B and D. If A failed and C
succeeded, retry A first. Once A succeeds, posting on A returns
`{"resumed": 2}` and puts B and D back into pending. The same transaction
reopens a completed batch. The scheduler applies the usual worker limits.
Repeating the request with no newly eligible items returns `{"resumed": 0}`.
After B and D succeed, post on either one to release E.

Only items recorded as dependency failures before their first lease qualify.
Every prerequisite must have succeeded without a stop reason. Existing reports
remain available. An item that ran and failed still requires individual review
and an explicit retry. The action rejects paused or cancelled batches, batches
with a continuation, and missing or unsuccessful prerequisites with HTTP 409.
A missing batch or a batch outside the owner's thread is unavailable.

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

Migration `0069_batch_dependency_state` adds a nullable eligibility marker.
Upgrade all workers before using the action. Older rows have no marker and
remain eligible only for the existing individual retry when failed. Downgrading
drops the marker. Reapplying the migration cannot restore it.

Migration `0052_batch_continuation` adds dependency edges and nullable follow-up data,
status and Run ID. Existing rows need no backfill. Upgrade all batch workers before
using dependencies. Do not downgrade with opted-in work outstanding; downgrade drops
new metadata while retaining items and reports.

Focused regressions cover dependency/retry ordering, SQL claims and recovery,
permission revocation, admission races, Goal limits and page reconnection. PostgreSQL
coverage uses `TEST_POSTGRES_URI`; browser backend timing is simulated.
