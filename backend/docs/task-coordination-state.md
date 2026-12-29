# Task coordination state

The coordination repository persists a unit of work and its ordered follow-up
inputs. Task IDs are independent of Thread and Run IDs. The Gateway can use
the repository to retain work identity when a later execution moves to a
different agent or thread.

Each call takes an owner resolved by the caller. Task creation deduplicates
requests per owner. Input submission deduplicates requests per task and
assigns consecutive sequence numbers. Reusing a request ID with changed
content returns a conflict. Input request IDs should include the source
namespace if more than one source can submit to a task.

A child inherits its parent's project. Dependencies are immutable and
refer to already-created tasks under the same owner, project, and parent.
A task can start after its dependencies succeed and its parent has started.
Success requires every
owned child to succeed and the accepted result to cover the current input
sequence. Failure can be recorded after all owned children settle.

Mutations within one task tree run under a shared root lock on PostgreSQL and
a short write transaction on SQLite. Callers pass the revision they used to
decide a start, finish, or cancellation. Completion also checks the execution
epoch and input sequence.

Requesting cancellation marks the task and its open descendants as cancelling
and advances their execution epochs in one transaction. Independent
prerequisites keep their state. A running caller can record cancellation
once it has confirmed that the subtree's executions have stopped. The
repository handles work state. Host admission, run control, and artifact
authorization belong to the execution integration.

## Managed workers

A signed-in caller can dispatch a task through the Gateway on a SQL-backed
installation. The following request starts a worker without a project. Pass
an optional `project_id` to create its thread in an existing project.

```http
POST /api/coordination/tasks
Content-Type: application/json

{
  "request_id": "review-27",
  "objective": "Review the report",
  "assistant_id": "lead_agent",
  "run": {"recursion_limit": 400, "thinking_enabled": true, "is_plan_mode": false}
}
```

The optional `run` object accepts a positive integer `recursion_limit` and
boolean `thinking_enabled` and `is_plan_mode` flags. Omit any field to use the
normal run default. Each admission caps the requested recursion limit at the
Gateway's current `max_recursion_limit`. The task view shows the requested
settings in `task.run_settings`, or `null` when the task uses defaults.
Settings are saved at creation and apply to every turn, including follow-ups,
approval responses, and restart recovery. Reusing a create request ID with
changed settings returns HTTP 409.

The response includes the task, its assignment (agent and thread), and the
latest execution. After the task has admitted a Run, replaying the same create
request returns the saved task view and its current `authorization_required`
value, even if the Worker grant has expired or the project is archived. Read the
same view with `GET /api/coordination/tasks/{task_id}`. Project assignment on a
new task requires an active project. Background tasks inherit the parent
conversation's project. If it becomes unavailable before creation, dispatch
fails without saving a task. A retry after deletion sees the unassigned parent.

A signed-in caller with `runs:read` can find their top-level tasks with
`GET /api/coordination/tasks`. Filter by `status` or `project_id`, and page
with `limit` (default 50, maximum 100) and `offset` (default 0). Results are
ordered by creation time newest first, with task ID descending as the
tie-breaker. The JSON array contains summaries with the task ID, objective,
project, status, saved run settings and timestamps. Use the task detail
endpoint for its assignment, execution and authorization state.

Top-level tasks have a partial index on owner, creation time and ID, restricted
to `parent_id IS NULL`. Both databases can scan it backward for newest-first
traversal. Offset pagination still scans the skipped entries.

The task-list index revision supports Alembic offline SQL generation for
both upgrade and downgrade. When two Gateways upgrade the same versioned
SQLite database, the second waits for the writer and reads its committed
migration version before applying any remaining revisions.

Add a follow-up with `POST /api/coordination/tasks/{task_id}/inputs` and a
JSON object containing `request_id` and `content`. The owner can replay an
accepted input with the same ID and content to get its original receipt
after task closure or grant expiry.
This applies to the task input and managed Run input endpoints. New inputs need
a valid Worker grant. A text message sent to the worker thread uses the same
queue. Streaming and wait callers observe the run that consumes their message.
To answer a pause from a task card, send `POST /api/coordination/tasks/{task_id}/resume`
with `request_id`, `value`, and `expected_execution_id` from the displayed
`execution.id`. The optional `expected_interrupt_id` accepts the pending
interrupt ID, clarification request ID, or tool approval request ID. A stale
pause returns HTTP 409. Retrying an accepted reply with the same request ID,
pause and value returns the current task view, even after the worker advances.

In the parent conversation, a worker update and `get_background_task` include
`pending_input.reply_to_execution_id` for a text clarification. Pass that ID
to `send_task_followup` with the user's answer. A `waiting_for_clarification`
checkpoint takes that answer before queued revisions. Omitting the ID queues
a revision. Forms, approvals and other interrupts remain in the worker.

Older `waiting_for_input` executions with `pause_kind: clarification` consume
the next inbox entry as the answer. Once input is queued, another reply
cannot jump ahead of it. Refresh the worker to see the current question.
Retrying an accepted reply with the same ID and content does not queue it twice.

The task owner can poll `GET /api/coordination/tasks/{task_id}/inputs`
to read the inbox in sequence order. Pass the last seen `sequence` as
`after` and set `limit` up to 100. Rows include the content, creation
time, and source (`task_api`, `run_input`, or `worker_chat`).
An input is `pending` while it can still enter a Run, `admitted`
with its `run_id` once a Run has accepted the turn, or `not_admitted`
when the task has closed to further work.

The Gateway freezes each turn before admission. The SQL transaction that
creates the native run locks the task tree, verifies the execution epoch,
and records the run ID. A follow-up that arrives during a turn advances
the input sequence. When that run completes, the worker continues on its own
thread with the outstanding inputs. If admission failed before a Run was
created, reopening the task sends the undelivered messages before the new
follow-up. Each task has one assignee per epoch.
Workers can use the agent's allowed subagents for local delegation.
The Gateway verifies the assignment before identifying the run as a managed
worker. Managed workers cannot start background batches or other persistent
workers.

`POST /api/coordination/tasks/{task_id}/cancel` accepts `expected_revision`.
The caller's own run authority must still hold `runs:read` and `runs:cancel`
when the request arrives; a caller that lacks them is rejected before anything
is written. For coordination tasks, the in-conversation `cancel_background_task`
tool is held to the same live check. The cancellation fences the owned subtree
before requesting run and native batch cancellation. If confirmation takes
longer than five seconds after the fence is committed, the response is HTTP 202
with status `cancelling`. The Gateway continues confirming in the background
and publishes `cancelled` once the runs have stopped and batch cancellation is
requested. A permission withdrawn after the check leaves the task `cancelling`
only if a remaining run or native batch operation needs that permission; it
then stays `cancelling` until the permission is restored and recovery or a
later authorized cancellation completes it. A fenced task with no active runs
or batches still finishes. Poll
`GET /api/coordination/tasks/{task_id}` for the status.

To refresh `expected_revision`, read `task.revision` from
`GET /api/coordination/tasks/{task_id}` or from the matching entry in
`GET /api/threads/{thread_id}/coordination-tasks`. Each request reads the
task revision and execution state from one database snapshot.
`GET /api/coordination/tasks` returns summaries without either field.
The task can still change after the read. If cancellation returns HTTP 409,
fetch the task again before deciding whether to retry.

A completed task links to the producing run's messages. For presented output
files, the Gateway stores the captured bytes with their SHA-256 hashes and
producing execution. The owner's task artifact URL continues to serve those
bytes after the source file changes. Capture uses the existing archive budgets
of 50 files, 50 MiB per file and 100 MiB per execution. The execution reports
`delivery_failed` if a presented file cannot be captured.

Use `GET /api/coordination/tasks/{task_id}/artifacts` to list the task's
deliveries, including files from earlier executions. The response lists
artifact IDs, source paths, hashes, sizes, producing `run_id` and `turn`,
and download URLs. Results are ordered by turn, then source path and ID.
Use `limit` (default and maximum 100) and `offset` (default 0) to page
through them. Files presented under the same path in different turns
have separate IDs and URLs. The task detail's `execution.artifacts` lists
deliveries produced by that execution.

## Authorization and restart recovery

Dispatch commits the task, grant, first Worker assignment and frozen turn in
one transaction. Recovery can admit the turn if the Gateway stops after that
commit. The grant expires after 24 hours. Both the minted deadline and every expiry check
use the database clock, because one Gateway dispatches the task while any
instance may admit its next Run or recover it after a restart; comparing host
clocks would let a lagging instance extend a grant and a fast one hide a live
task from recovery. The Gateway revalidates the owner's account, session
version, permissions and current grant on each host operation. Grant
replacement and Run admission share the task tree lock.

The Gateway can also mint a grant for an authenticated IM adapter after looking
up the sender's current channel connection. Disconnecting or replacing the
binding invalidates the grant. The adapter entry point runs inside the Gateway.
IM commands and delivery are covered by a later stage of
[RFC #8345](https://github.com/bytedance/deer-flow/issues/8345).

On startup and periodically, the Gateway reconciles open tasks with grants.
It observes live Runs, records results from committed terminal Run evidence,
and retries frozen admissions with their original idempotency key.

After shutdown or orphan recovery, the Gateway retries an ordinary worker
message turn only when the database confirms its Run never started. The retry
sends the frozen messages first, followed by queued inputs in sequence order.
Input receipts follow the replacement Run. Until it is admitted the inputs
are pending. Starting the Run atomically clears eligibility for this retry. A started
worker can continue from its own pending checkpoint. Without a safe
continuation, the task fails and queued inputs remain unadmitted. The thread
input list reports these as `not_applied` so the chat stops polling. Recovery
finishes outstanding cancellations without replaying the cancelled work.

Pending approvals still require an explicit response. If the original Run
acknowledged a reply that failed before graph entry, the recovered checkpoint
offers only rejection. An unsupported decision leaves the pause intact.
Recovery follows the original approval through title generation and history
backfills, even if the head changes between reads. An earlier text answer
in the same task does not count as a tool decision. On rejection, the worker
retains its title and the cached run durations and message attribution.

A background worker's update is linked to its parent Run in the admission
transaction. At startup the Gateway checks that the update still belongs to
that Run, the latest worker execution and the same parent conversation. It
consumes the update as the Run starts, or interrupts an obsolete Run without
invoking the parent agent. Recovery can admit a new attempt after a failure
or Gateway shutdown before that transition, while the update is current and the
previous attempt is still the latest Run on the parent conversation. A live
attempt holds its place. User cancellation and the delivery transition both
retire the update.

While an interrupt reply awaits Run admission, the Gateway defers any
undelivered pause update. Admission retires that update. If the reply rolls
back, recovery can deliver the original question to the parent.

The task view reports `authorization_required` when an open task lacks a
valid grant or its current permissions no longer cover the work. Recovery
waits for permission to return and can then continue with the same grant if
it remains valid. Older tasks created before the migration need a grant.
An authorized owner can renew with `PUT /api/coordination/tasks/{task_id}/authorization`
or revoke with `DELETE /api/coordination/tasks/{task_id}/authorization`.
The Grant table stores only authority metadata and the binding generation.

## Coordinator tasks

Send `"coordinator": true` when creating a Task that needs decomposition.
The Gateway starts a planning Run with two model tools. `inspect_task` reads
the root and recent child statuses. `submit_task_decision` commits up to eight
child tasks in dependency order. The planner uses the default configured
model. The requested assistant is the default Worker for the plan.
The planner applies the configured PII redaction to user text before each
model call. Planned child Tasks inherit the root's saved Worker run settings.
Each planning step retries once after a temporary provider error or a malformed
tool call. A second failure ends that planning step with an error.

The Gateway binds the decision to the planner's Run, the root revision and
the covered input sequence. It checks the root and the current grant under
the same tree lock used by cancellation. An accepted decision records the
child IDs and their Worker assignments together. A retry of that decision
reuses those IDs. A change to an accepted decision returns a conflict.

The Gateway admits a queued child when its prerequisites succeed. It freezes
the visible prerequisite reply text into the dependent Worker's input. An
unsuccessful prerequisite prevents admission and settles its dependents as
failed. Children share the root's revocable authorization.

The parent task view lists child IDs, statuses, result references and artifact
endpoints, including children from earlier plans. Only the current plan's
children determine the root outcome. After restart, the
Gateway continues from the saved decision or retries a planner interrupted
before it committed. A replay reuses the original input message IDs. Later
input stays in the same Task's inbox.
