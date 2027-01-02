# API Reference

This document provides a complete reference for the DeerFlow backend APIs.

## Overview

DeerFlow backend exposes two sets of APIs:

1. **LangGraph-compatible API** - Agent interactions, threads, and streaming (`/api/langgraph/*`)
2. **Gateway API** - Models, MCP, skills, uploads, and artifacts (`/api/*`)

All APIs are accessed through the Nginx reverse proxy at port 2026.

For agent conversations, clients can either pre-create a thread
(`POST /api/langgraph/threads`) or start immediately with the stateless stream
endpoint (`POST /api/langgraph/runs/stream`). The latter auto-creates a thread
and returns `thread_id` and `run_id` in the response `Content-Location` header.

## Authentication

Browser sessions authenticate with the `access_token` session cookie issued at
login. Programmatic clients can instead use a **personal access token (PAT)**
sent as a Bearer credential:

```http
POST /api/threads/search
Authorization: Bearer dfp_...
Content-Type: application/json

{}
```

PATs require a configured database backend (SQLite/PostgreSQL) — on the
memory-only backend, Bearer credentials are rejected and PAT management routes
return `503`.

### Account Preferences

`GET /api/v1/auth/preferences` returns the signed-in browser user's six
preferences. `PATCH` updates only explicitly supplied fields and returns `204`.
Both require `X-Expected-User-Id` matching the session user; PATCH also requires
the normal `X-CSRF-Token` header. The expected ID is a stale-tab guard, not an
authorization credential. PAT, internal, and auth-disabled callers receive
`403`; a different session user receives `409`.

```json
{
  "notification_enabled": false,
  "model_name": "my-model",
  "mode": "pro",
  "reasoning_effort": "high",
  "locale": "zh-CN",
  "nav_layout": {
    "version": 1,
    "primary": ["search", "chats", "agents"],
    "more": ["usage"]
  }
}
```

All six fields accept `null` to restore the default. `mode` accepts `flash`,
`thinking`, `pro`, or `ultra`; `reasoning_effort` accepts any token of at most
32 letters, digits, `_`, `.`, or `-`, such as `minimal`, `low`, `medium`,
`high`, `max`, or `xhigh`; `locale` accepts `en-US` or `zh-CN`; model names are
at most 200 characters. `nav_layout` is the web app's sidebar menu order:
an object with an integer `version` of at least 1 and `primary`/`more` arrays
of item keys, each array at most 50 entries of 1-64 characters that are valid
UTF-8 text. Only the
structure is validated; item keys are owned by the web app and unknown keys
round-trip unchanged. A version newer than the reader understands still
round-trips as long as the shape matches; a shape change needs a new
preference key. The whole object is replaced on patch (no nested merge), and
`null` restores the shipped menu. Unknown fields and
invalid values return `422`. Missing preferences read as `null`; the GET
response always includes every key so clients can detect an older Gateway by
key absence. Separate-field
patches preserve each other's changes, and same-field writes are last-commit-wins
(for `nav_layout`, the whole layout).
Storage requires SQLite or PostgreSQL (`503` when unavailable). Browser
notification permission remains device-local and is not changed by this API.
`locale` is the web UI language; the web app writes it after sign-in and on
every language switch, and scheduled-task IM notices and the IM `/connect` and
`/goal` replies are written in it (without it they use
`channel_connections.notification_locale`).

### Personal Access Tokens

Base URL: `/api/v1/auth`

PAT management requires an **interactive session** (a PAT cannot manage PATs
or change passwords, so a leaked automation token cannot mint fresh
credentials). The raw token is returned **exactly once** at creation; only its
SHA-256 digest is stored server-side.

#### Create Token

```http
POST /api/v1/auth/pats
Content-Type: application/json
```

**Request Body:**
```json
{
  "name": "ci-runner",
  "scopes": ["threads:read", "runs:create", "runs:read"],
  "expires_in_days": 90
}
```

- `scopes` — subset of the route permissions: `threads:read`, `threads:write`,
  `threads:delete`, `runs:create`, `runs:read`, `runs:cancel`, `projects:read`,
  `projects:write`, `projects:delete`, `agents:read`, `agents:write`; plus the
  PAT-only scopes `schedules:read`, `schedules:write`, `subagents:read`,
  `subagents:write` (see [Agent configuration](#agent-configuration-by-pat)).
  A PAT can only *narrow* its owning user's permissions, never widen them.
- `expires_in_days` — optional (`1`–`365`); omitted means the token never expires.

**Response (`201`):**
```json
{
  "id": "0f0c6e6a-...",
  "name": "ci-runner",
  "scopes": ["runs:create", "runs:read", "threads:read"],
  "expires_at": "2026-11-25T10:30:00Z",
  "created_at": "2026-08-27T10:30:00Z",
  "token": "dfp_..."
}
```

Save `token` immediately — it cannot be retrieved again.

#### List Tokens

```http
GET /api/v1/auth/pats
```

Returns the caller's tokens with `last_used_at` / `revoked_at` audit fields;
never returns digests or raw tokens.

#### Revoke Token

```http
DELETE /api/v1/auth/pats/{pat_id}
```

Revocation is immediate.

### PAT Constraints

- A request carrying an `Authorization` header that fails validation gets a
  hard `401` — it never falls back to the session cookie.
- **Cancel capability requires `runs:cancel` on every request dimension that
  carries it**, not just the dedicated cancel route: `?action=interrupt|rollback`
  on `POST /api/threads/{thread_id}/runs/{run_id}/stream` (action-less joins
  stay at `runs:read`), and `multitask_strategy=interrupt|rollback` on run
  creation (the default `reject` stays at `runs:create`). Joining a run's
  stream is pure observation — an observer disconnecting never cancels the run.
- **Route-level default-deny:** PAT requests are admitted only to the
  thread/run lifecycle routes the v1 scopes govern — `POST /api/threads`
  (create), `POST /api/threads/search` (list), `GET/PATCH/DELETE
  /api/threads/{thread_id}`, the thread `goal`/`state`/`compact`/`history`/
  `branches` subroutes, and exactly the implemented `/runs` subroutes
  (`GET|POST /api/threads/{thread_id}/runs`, the POST-only `stream`, `wait`,
  `regenerate/prepare`, and `edit-regenerate/prepare` collection endpoints,
  `GET /api/threads/{thread_id}/runs/{run_id}` plus its `cancel` (POST),
  `join`/`messages`/`events`/`workspace-changes` (GET), and
  `GET|POST .../runs/{run_id}/stream`), plus `POST /api/runs/stream|wait` and
  `GET /api/runs/{run_id}/messages|feedback`. A route added under `/runs` is
  denied until explicitly added to the policy.
  Besides those, only the routes under [Agent configuration by
  PAT](#agent-configuration-by-pat) are admitted, each behind its scope.
  Every other authenticated route — memory, models, MCP/skills
  config, integrations, channels, uploads — answers `403` to PAT callers
  regardless of scopes. Scope enforcement alone only constrains
  permission-decorated routes, so the allowlist is the outer boundary;
  session-cookie callers are unaffected.
- PAT credentials never carry admin capability, even when the owning user is
  an admin. This includes extension-contributed admin routes: the extension
  principal projection suppresses every admin signal for PAT callers. The one
  opt-in exception is the managed-subagent writes below.
- Revoking or deleting the owning user invalidates their PATs on the next
  request.

### Agent configuration by PAT

A pipeline that deploys agents, their managed subagents and schedules can use a
PAT instead of a password session. Set `agents_api.enabled` to `true` in
`config.yaml` to use the agent management API. The deployment routes require
the scopes and permissions below.

| Routes | Scope | Also required |
|---|---|---|
| `GET /api/v1/auth/me` | any | — |
| `GET /api/agents`, `GET /api/agents/check`, `GET /api/agents/{name}` | `agents:read` | — |
| `POST /api/agents`, `PUT`/`DELETE /api/agents/{name}` | `agents:write` | — |
| `GET /api/scheduled-tasks`, `GET /api/scheduled-tasks/{task_id}`, `GET .../{task_id}/runs`, `POST /api/scheduled-tasks/preview-cron`, `POST /api/scheduled-tasks/preview-time` | `schedules:read` | `threads:read` |
| `POST /api/scheduled-tasks`, `PATCH /api/scheduled-tasks/{task_id}`, `POST .../{task_id}/resume`, `POST .../{task_id}/trigger` | `schedules:write` | `threads:write`, `runs:create` |
| `DELETE /api/scheduled-tasks/{task_id}`, `POST .../{task_id}/pause` | `schedules:write` | `threads:write` |
| `GET /api/subagents` | `subagents:read` | — (prompts stay hidden, as for non-admins) |
| `POST /api/subagents`, `PUT`/`DELETE /api/subagents/{name}` | `subagents:write` | the token's owner is an admin |

A denied scope answers `403` with `Permission denied: <scope>`. The user
profile (`/api/user-profile`), agent import and export stay session-only.
`subagents:write` is the only scope that carries admin capability, and only on
the three managed-subagent write routes: an admin's token holding it still
gets `403` on every other admin route.

## LangGraph-compatible API

Base URL: `/api/langgraph`

The public LangGraph-compatible API follows LangGraph SDK conventions. In the unified nginx deployment, Gateway owns `/api/langgraph/*` and translates those paths to its native `/api/*` run, thread, and streaming routers.

### Threads

#### Create Thread

```http
POST /api/langgraph/threads
Content-Type: application/json
```

**Request Body:**
```json
{
  "metadata": {}
}
```

Optional `assistant_id` binds the thread to `lead_agent` or a custom agent.
After trimming, lowercasing and mapping `_` to `-`, a custom name must contain
only letters, digits and hyphens; any other value is rejected with `422`.
Branches preserve valid stored IDs, including their original spelling. If a
legacy source has an invalid ID, its new branch stores `null` and uses the lead agent.

`metadata` is stored on the thread as sent and copied into its first
checkpoint, except for the keys the server owns there: `step`, `source`,
`writes`, `parents`, `created_at`, `counters_since_delta_snapshot` and
`deerflow_agent_name`.

**Response:**
```json
{
  "thread_id": "abc123",
  "created_at": "2024-01-15T10:30:00Z",
  "metadata": {}
}
```

#### Get Thread State

```http
GET /api/langgraph/threads/{thread_id}/state
```

**Response:**
```json
{
  "values": {
    "messages": [...],
    "sandbox": {...},
    "artifacts": [...],
    "thread_data": {...},
    "title": "Conversation Title"
  },
  "next": [],
  "config": {...}
}
```

#### Get Thread History

```http
POST /api/langgraph/threads/{thread_id}/history
```

Set `before` to the last checkpoint ID from the previous page. The next page
includes that checkpoint if it still exists, followed by older checkpoints,
up to `limit` entries total. If checkpoint retention removed the cursor, the
page starts with the first surviving older checkpoint, if any. Skip the first
entry only when its `checkpoint_id` equals `before`.

Only the newest entry carries `messages`, the `goal` while it is active, and
`goal_outcome` (the latest met goal, kept until the next goal change). Older
entries carry only `title` and `thread_data`. `goal_outcome` is server-owned:
state updates and run input that include it are rejected with 400.

External state updates and run input that supply a non-null `goal` must include
a string `objective` that is non-empty after whitespace normalization and at
most 4,000 normalized characters. Invalid values return 400 before state writes
or run admission. Optional goal timestamps and counters are not required or reset.
When present, `continuation_count`, `max_continuations`, `no_progress_count` and
`max_no_progress_continuations` must be non-negative integers; booleans, numeric
strings, floats and null values are rejected with 400. Valid counters and limits
are preserved, including an already-used continuation budget.
Goal payloads must be state values, not reducer control wrappers: the reserved
`__overwrite__` key and `type: "__overwrite__"` are rejected with 400 at both
external boundaries. Ordinary `type`/`value` fields remain compatible.
`goal: null` retains its existing semantics: it clears a state update's goal,
but does not replace a goal through run input.

A state update's optional `as_node` names the graph node recorded as the
writer, and defaults to `manual_state_update`. It must be a name LangGraph can
register as a node: `__start__`, `__end__`, LangGraph's other reserved names and
names containing `:` or `|` are rejected with 422 before anything is written.

Replaying messages from an earlier root checkpoint, including response regeneration, preserves
the thread's current goal and continuation budget. A cleared or achieved goal
is not restored from history. A valid goal explicitly supplied in run input
still replaces it. Historical replay clears the old `goal_outcome`, because
the previous answer's verdict does not certify the replacement answer.

#### Branch and Replay Lookup

`POST /api/threads/{thread_id}/branches`,
`POST /api/threads/{thread_id}/runs/regenerate/prepare`, and
`POST /api/threads/{thread_id}/runs/edit-regenerate/prepare` share a deadline
for finding the replay base on the checkpoint lineage. If that lookup expires,
the response is HTTP 504 with detail
`Timed out resolving the checkpoint before the target user message`.

### Runs

#### Submit an input while a Web run is active

`POST /api/threads/{thread_id}/runs/{run_id}/inputs` accepts JSON with
`request_id`, `text`, `mode` (`queue` or `steer`), and optional `context`.
To queue attachments, send multipart form data with the JSON in `input`
and one `files` part per file. Set `mode` to `queue`. The text may be empty
when the message includes files. Upload limits and thread write permission
apply.

After a Gateway crash, listing inputs or retrying a Steer update checks the
original graph execution's checkpoint. A saved update becomes `applied` and
retry returns HTTP 409. A confirmed undelivered update becomes `not_applied`
and can be retried. If the checkpoint is unavailable or an older Run lacks
enough evidence, the update stays `applying` and retry returns HTTP 409
until the Gateway can verify delivery. For unresolved legacy inputs, each Gateway
may defer the next checkpoint lookup on list requests for 30 seconds. Explicit
retries always recheck immediately.

On an ordinary Web thread, if the current turn or a queued follow-up asks the user a question, remaining
queued inputs stay available as `not_applied`. Answer the question, then retry
or remove those inputs. Their text and staged attachments are retained.
The same recovery applies if the thread is busy, an approval is pending,
the selected tool approval mode is unavailable or the model is no longer
configured. The input returns to `not_applied` only after every dispatch
attempt is known to have failed before admission. An uncertain attempt
stays `dispatching` so a retry can reconcile the original run.

Managed worker threads use a task inbox for queued text. While the worker is
waiting for clarification, those entries remain pending. Answer in the worker
chat; the answer runs in its own turn before the inbox continues. A queued
task update does not answer the question. Managed workers accept text only.

The input receipt and `GET /api/threads/{thread_id}/inputs` show attachment
names and sizes. Files become readable by the Agent when the queued message's
run starts. An available filename is preserved. If a name is taken, the
Gateway picks an available name and remembers it for publication retries.
An attachment input stays dispatching until the files are published. If its
run stops before publication starts, or publication fails before the Agent
receives the message, the same input can be removed or retried without another
upload. An uncertain dispatch or publication outcome reuses the accepted run.
On startup, the Gateway
cleans up abandoned staging directories older than 24 hours.
Remote sandboxes without thread-data mounts need Python 3 to publish queued
attachments and reconcile partial transfers.

#### Create Run

Execute the agent with input.

On a normal follow-up at the current thread head, the worker preserves completed
tool results visible in thread state from the last batch, along with state
updates from those tasks (such as viewed image metadata), even if the next
checkpoint was never saved. Explicit input fields take precedence over recovered
fields other than messages. Sending a message does not resume unfinished
tools. Explicit checkpoint replay and approval resumes follow separate paths.

```http
POST /api/langgraph/threads/{thread_id}/runs
Content-Type: application/json
Idempotency-Key: <unique key for this logical request>  # optional
```

The thread-scoped create, stream, and wait endpoints accept an optional
`Idempotency-Key` header. Retrying with the same authenticated user, `thread_id`,
and key reuses the existing run instead of executing the input again. With
SQLite or PostgreSQL, a finished run can still be replayed after a Gateway
restart while a later run or an artifact archive is active on the same thread.
Replaying a key does not interrupt or roll back that later work. The key is
shared across `/runs`, `/runs/stream`, and `/runs/wait` for a given user and
thread, so the same key string cannot back two different calls even across those
endpoints. Reuse is bound to the original `input`, `assistant_id` and
`conversation_references`; a retry that changes them returns 409. When
`command.resume` takes precedence over `input`, reuse instead requires the same
resume value, assistant and conversation references. Resume values must be strict
JSON with finite numbers, with or without an idempotency key; booleans, integers
and floats remain distinct when comparing keyed retries. Generate a new key for every intentional user
action; reuse a key only when retrying that same action after an uncertain HTTP
result. Keys may be at most 255 characters. Trusted internal callers (the IM
channel manager) get keys scoped by user only: the same key sent for another
thread returns 409 instead of starting a run, because a redelivered IM message
may be requested on a new thread after `/new`. Stateless `/api/langgraph/runs/*`
endpoints do not support this header because requests without an explicit thread
create a new temporary conversation.

When an `input.messages` entry has no usable `id`, the Gateway assigns one
before persisting the run input and invoking the graph. The same ID then appears
in the run record and checkpoint, so a client rejoining an active run can match
the two copies. Caller-supplied nonempty IDs are preserved. For keyed requests,
the generated IDs are stable for retries with the same thread and key; unkeyed
runs receive fresh IDs. During a rolling upgrade, route keyed requests with
ID-less input and their retries to upgraded Gateway workers until all workers
are upgraded. An older worker may reject a retry against a newly stamped run
record with 409.

**Rolling upgrades and keyed resume:** route all initial submissions and retries
containing both `command.resume` and `Idempotency-Key` to upgraded Gateway workers
only, across `/runs`, `/runs/stream` and `/runs/wait`, until every worker serving
these endpoints is upgraded. Older workers ignore `runs.idempotency_request_json`
and compare only `input`, so with `input: null` they can reuse an `approve` run
for a conflicting `deny` request. If version-aware routing is unavailable, pause
keyed resume traffic until the rollout completes, or replace all old workers
before accepting it again. The additive migration preserves old-reader run-history
compatibility, not mixed-version resume admission safety. Upgraded workers return
409 for identity-less legacy resume rows, including identical decisions; inspect
the original run and current thread state before submitting a new intentional
action with a fresh key. Removing the header is not a retry workaround: it makes
the request non-idempotent.

Retrying a still-running run that this worker cannot stream returns 409 from
`/runs/stream` (`Run ... is not active on this worker and cannot be streamed`)
with no `Retry-After`. The same shape on `/runs/wait` returns 200
`{"status": "<durable status>", "error": ...}` without blocking for a final
state. Retrying a finished run through `/runs/wait` also returns that durable
status payload rather than the latest thread checkpoint: a later run on the
same thread may have advanced the head, and `/wait` does not claim that head
as this run's result. Even if the event stream expires before the retry reads
its first event, `/wait` returns the durable status after completion, not the
status at admission time. The original creating `/wait` still
reads the checkpoint identified by its worker, even if a later run finishes first.
If that checkpoint is unavailable, it returns the run status and error.
Stateless `/api/runs/wait` returns that same durable status payload for a reused
or store-backed run instead of a checkpoint, refreshing store-backed state and
waiting on cross-process streams the same way.
Retrying a finished run whose SSE log is gone emits a `gap` frame
(`stream_replay_gap`, `recovery: reload_durable_state`) on the creating
`/runs/stream` endpoint and closes without an `end` frame; reload durable
thread/run state instead of treating the stream as empty. Observer joins of
that same run still end with `end`. Stateless `/api/langgraph/runs/stream`
does not accept this header and keeps the existing missing-stream close of
`end`; the `gap` signal is only on a thread-scoped creating retry.

`on_disconnect` governs the creating request of `/runs/stream` and `/runs/wait`,
thread-scoped and stateless. With the default `cancel`, the Gateway interrupts
the run once when the client closes the connection before the run ends, for
example after a client or proxy read timeout, so a retry on the same thread is
admitted once the cancellation completes. The run can read `interrupted` while
it is still finalizing, so a retry may briefly get 409; back off and retry.
`continue` keeps the run going; read
its result from the run record and thread state. A run that ends first is never
cancelled. Observer joins never cancel. Neither does a `/runs/stream` or
`/runs/wait` retry with the same `Idempotency-Key`, whether the run is on this
worker or another, nor a stream or wait on a managed coordination worker's
thread, whose run the task driver started.

**Request Body:**
```json
{
  "input": {
    "messages": [
      {
        "role": "user",
        "content": "Hello, can you help me?"
      }
    ]
  },
  "config": {
    "recursion_limit": 100,
    "configurable": {
      "model_name": "gpt-4",
      "thinking_enabled": false,
      "is_plan_mode": false
    }
  },
  "stream_mode": ["values", "messages-tuple", "custom"]
}
```

**Stream Mode Compatibility:**
- Use: `values`, `messages-tuple`, `custom`, `updates`, `debug`, `tasks`, `checkpoints`
- Unsupported modes, including `messages`, `events`, and `tools`, return `422` before a run is created. DeerFlow never substitutes `values` for an unsupported mode.

**Run Option Compatibility:**
- Supported concurrency strategies: `reject`, `rollback`, and `interrupt`
- Compatibility default: `if_not_exists="create"`; this matches DeerFlow's current behavior
- When DeerFlow detects new or modified regular files under `/mnt/user-data/outputs`, it checks whether `present_files` or `present_shared_artifact` presented at least one of those files or a directory containing one. Ordinary runs record the result with `advisory` enforcement and can succeed even if no presentation matches or the terminal receipt cannot be persisted. If the run participates in a goal or the worker cannot read the goal state, enforcement is `required`. The run then needs both a match and a persisted terminal receipt to succeed. Runs without changed outputs retain ordinary conversational behavior. `artifact_delivery` is not a client-settable run option. A run failed this way is stored as `error`, and its stream carries an `error` event (name `RunError`) with the delivery message before `end`, matching the `/wait` error envelope and the step-limit event described under `recursion_limit`. Any other terminal `error` the worker commits after the graph ends — an unpersisted delivery receipt, or a scheduled-goal cleanup that failed — publishes the same event with that error message.
- Unsupported options return `422`: `webhook`, `stream_resumable=true`, `after_seconds`, `feedback_keys`, any non-null `on_completion` value (including the SDK values `"complete"` and `"continue"`), `if_not_exists="reject"`, and `multitask_strategy="enqueue"`
- `stream_resumable=false` is accepted: it is the LangGraph SDK's default and requests the non-resumable stream DeerFlow already serves
- Undeclared SDK options, including `checkpoint_during` and `durability`, also return `422` instead of being silently discarded

**Request Validation:**
- `config.configurable` and `config.context` must be objects or `null`; any other value returns `422` (`invalid_run_config_section`)
- An `assistant_id` that does not normalize to letters, digits and hyphens returns `422`, as does a non-string `agent_name` in `config.configurable`, `config.context` or `context`
- A message in `input.messages` that cannot be parsed returns `400` naming its index
- A bootstrap run (`is_bootstrap`) with no `agent_name` in its run context (`context` or `config.context`) returns `403` unless the caller is an admin. Its `setup_agent` call would replace the default agent's `SOUL.md`, which every user's default agent reads; a name only in `config.configurable` does not reach that tool. A personal access token never counts as an admin here, and an internal caller such as an IM channel is judged by the owner it acts for
- These checks run before a run is created

When outputs changed during the run, `run.delivery` events retain the Slice 1
facts (`presented`, `paths`, and `by_tool`) and add `produced_paths`,
`presented_paths`, `matched_paths`, plus an explicit verdict: `verification`,
`stage` (`presented`, `mismatched`, or `not_started`), and `satisfied`. Receipts
for runs without changed outputs keep their existing shape.

##### Recursion Limit

LangGraph's `recursion_limit` counts super-steps (graph node executions), not
model or tool turns: `create_agent` compiles each middleware hook into its own
node, so one turn costs the model and tools nodes plus one node per
`before_model` / `after_model` hook in the assembled chain.

Lead Agent runs default to `lead_agent.max_turns` (default `50`; one turn is one
model call plus the tools it runs). The runtime converts it into super-steps
from the middleware chain the run actually assembled. Precedence:

1. A valid positive `recursion_limit` in the request body is a raw super-step
   override and takes precedence; the Gateway clamps it to
   `max_recursion_limit` (default `1000`).
2. Otherwise Lead Agent runs use the budget resolved from
   `lead_agent.max_turns`; it is operator-owned and is not clamped by
   `max_recursion_limit` (a resolved value above the ceiling logs a warning and
   is honored).
3. When `lead_agent.max_turns` is `null` (or the run uses a bare graph), the
   top-level `recursion_limit` from `config.yaml` (default `100`) is the raw
   super-step fallback. Invalid or non-positive request values fall back to the
   applicable server default.

Scheduled-task launches do not take a client body; they use
`scheduler.recursion_limit` from `config.yaml` (default `1000`, a raw
super-step override). All top-level fields are read per run, so edits apply to
the next request without restarting the Gateway. IM channel runs get the same
defaults unless a channel `session.config` sets `recursion_limit` (GitHub
channel runs have their own floor; see
[CONFIGURATION.md](CONFIGURATION.md#recursion-limits)); embedded
`DeerFlowClient` runs retain their own defaults and override paths. When the
current graph invocation has a terminal checkpoint at the limit, the Gateway
finalizes the run normally. A run with work remaining at the limit ends with
status `error` and `stop_reason: "recursion_capped"`. Its stream `error` event
and the `/wait` error envelope use the name `GraphRecursionError`, and the
message lists up to five outputs the run created but did not present.

Clients polling `GET /api/threads/{thread_id}/runs/{run_id}`, the run list or
its paginated form receive an `error` string when `status` is `error`. For
`recursion_capped`, it explains the step limit, includes the effective limit
when available and suggests continuing the conversation. Use `stop_reason`
for programmatic handling. Other failures return a generic summary to keep
exception details private. Non-error runs omit the field. The run messages
endpoint returns conversation messages and does not carry stream error frames.

`POST .../runs/wait` and `POST /api/runs/wait` also always return a non-empty
`error` string when `status` is `error`: the recorded message when present, the
step-limit explanation for `recursion_capped` records without one, or
`"Run failed."` otherwise. `__error__.message` matches that `error` string.

**Configurable Options:**
- `model_name` (string): Override the default model
- `thinking_enabled` (boolean): Enable extended thinking for supported models
- `is_plan_mode` (boolean): Enable TodoList middleware for task tracking

**Client Context:**

Top-level `context.locale` accepts `en-US` or `zh-CN` as the current run's
preferred response and automatic DeerMem-writing language. Explicit user
language requests take precedence. Unsupported values are ignored. The value
is runtime-only and is not a checkpoint `configurable` default; legacy
`config.context.locale` is also validated, with an explicit null/invalid
top-level value clearing it. Omitting a locale retains language inference.
Scheduled runs and MCP task notification runs currently omit this preference;
the owner's saved locale localizes scheduled IM notices only, not those runs'
replies or memory writes.

A custom client can describe what it can display under top-level
`context.client`, so the agent and its skills can choose an output shape that
fits (for example a CSV download or a chart).

```json
{
  "input": {
    "messages": [
      {
        "role": "user",
        "content": "Analyze this dataset"
      }
    ]
  },
  "context": {
    "client": {
      "name": "custom-analytics-frontend",
      "capabilities": {
        "artifacts": true,
        "csv_download": true,
        "charts": true
      },
      "preferences": {
        "csv": "present",
        "chart": "present"
      }
    }
  }
}
```

The Gateway keeps only `name` (at most 80 characters), `capabilities` (boolean
flags) and `preferences` (string, number or boolean values; strings at most 200
characters, integers at most 2^53 − 1 in magnitude), reading only the first 32
entries of each map. Keys must match `^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$`;
whitespace is collapsed, and other fields, nested values and non-finite numbers
are dropped. Dropped fields are logged at debug level without their values. The
result reaches `runtime.context["client"]` only, never `configurable` or the
checkpoint. The legacy `config.context.client` input is sanitized the same way;
`config.configurable.client` is ignored. Both nested config locations omit
`client` when saving a run record or returning its configuration through the
runs API. Cleanup leaves the caller's request object unchanged. Reading an
older record also omits these fields without rewriting the stored record.

On every model call the lead agent receives the current value as one hidden,
user-role `<client_context>` block placed after the system prompt, with the
values framed by the same `--- BEGIN/END USER INPUT ---` markers as the user's
own message. It is never system text and never written to the thread history.
A run without a usable client value in either supported input location has
no block; only the current request's value applies.

- Capabilities and preferences are advisory hints, not enforcement. A client
  that must never receive some output still has to enforce that outside the
  model, in server-side policy or in the client itself.
- `name` is informational only. Never use it for authorization or identity;
  trust comes from the authenticated principal.
- Send the same `client` object on each run from the same client. Placement
  after the system messages keeps an unchanged client ahead of the growing
  conversation, allowing the message prefix to remain stable across runs.
  Changing or omitting it can invalidate reuse of the following conversation
  prefix. Actual cache hits, cost and latency depend on the model provider;
  offline message-order tests do not establish those outcomes.
- Subagents and embedded `DeerFlowClient` runs do not receive it; the lead
  agent decides the user-facing output shape. Runs the server starts
  (schedules, IM channels, GitHub agents, MCP notifications, and extensions
  unless the plugin passes a `client`) carry none, even on a thread a custom
  client opened. A thread does not retain a "last-seen client" for future
  tasks: a launcher must explicitly supply its own current hints if needed.
  Existing channel-specific response formatting is unchanged.

**Response:** Server-Sent Events (SSE) stream

```
event: values
data: {"messages": [...], "title": "..."}

event: messages
data: {"content": "Hello! I'd be happy to help.", "role": "assistant"}

event: end
data: {}
```

#### Request a structured final answer

For a thread-scoped `POST /api/langgraph/threads/{thread_id}/runs`,
`/runs/wait` or `/runs/stream`, supply an inline JSON Schema in the top-level
`context.final_response_schema`. Omitting it leaves the normal run unchanged.
For example, a resource-creation caller could require an ID on success.

```json
{
  "assistant_id": "lead_agent",
  "input": {"messages": [{"role": "user", "content": "Create the requested resource."}]},
  "context": {
    "final_response_schema": {
      "type": "object",
      "properties": {
        "outcome": {"enum": ["succeeded", "failed"]},
        "resource_id": {"type": "string", "minLength": 1}
      },
      "required": ["outcome"],
      "if": {"properties": {"outcome": {"const": "succeeded"}}},
      "then": {"required": ["resource_id"]},
      "additionalProperties": false
    }
  }
}
```

Use a Draft 2020-12 schema with an explicit root `"type": "object"` and no
references. The shared validator reserves `$ref`, `$dynamicRef` and
`$recursiveRef` throughout the schema, including property names.
The validator treats `format` as an annotation only. For example, a string
can pass `"format": "email"` even if it lacks an `@`. Use `pattern` to
enforce a specific rule or validate the address in your application.

The canonical schema and answer each have a 64 KiB UTF-8 limit
and a nesting limit of 32. Invalid schemas, including explicit null, return
422 before execution. Temporary validator unavailability returns 503.
Admitted runs wait for a validation slot within the validation timeout.
If a decimal loses precision during validation or serialization, the Gateway rejects the
schema with 422 or the worker marks the answer `invalid`. Use JSON integers
or strings for large identifiers.
Stateless requests, managed worker runs and schemas passed via `config`
are unsupported.

Read the completed run with `GET /api/langgraph/threads/{thread_id}/runs/{run_id}`.
Background creation still returns immediately. Streaming clients can follow
the `Content-Location` header after completion or a replay gap. The original
chat messages and SSE events are unchanged. An example run detail excerpt follows.

```json
{
  "status": "success",
  "output_status": "ready",
  "structured_response": {"outcome": "succeeded", "resource_id": "r-42"}
}
```

| `output_status` | Meaning and caller action |
| --- | --- |
| `ready` | Consume `structured_response`. Validate business facts against authoritative tool receipts. A valid object can describe a business failure. |
| `needs_input` | This run paused for input. Check the current thread for an outstanding question or approval. Send the schema again on the new answering run. |
| `invalid` | The final answer could not be validated or formatted. Inspect the original messages and receipts before deciding what to do. |
| Absent | No schema was supplied, the run is active, or no complete answer was confirmed, for example after cancellation, an error or a hard stop. |

Only `ready` includes an object. `status` continues to describe execution.
An approval that has since been answered can leave the original run at
`success` with its historical `needs_input` result. The answering run owns
its own result. Subagent approvals handled inside an active run do not end it.

The worker validates the complete visible root answer after tool calls
and goal continuations. A match costs no additional model call. For a
mismatch, the worker may send the schema and answer to the run's model in
one tool-free formatting call, then validate again. This can add latency
and model charges. Keep secrets out of schemas. A missing or invalid result
never triggers another business action.

A completed `/wait` adds these fields to the original checkpoint response
or to the durable status response on replay. Reading this result requires
`runs:read` in addition to `runs:create` for `/wait`. The result lives on
the run and never becomes thread state. With the same `Idempotency-Key`,
adding, dropping or changing the schema on either an input or a resume
returns 409. Reordering object keys is safe. Use a new key for each new
turn. During upgrades, send schema-bearing requests and all their retries
only to upgraded Gateways, or wait until every worker has been upgraded.

#### Referencing a previous conversation

With `read_conversation` enabled in `config.yaml` (see [configuration](CONFIGURATION.md#reading-referenced-conversations)),
Gateway API callers can attach up to three explicit references to create/stream/wait requests:

```json
{
  "input": {"messages": [{"role": "user", "content": "Use the requirements agreed in the referenced conversation."}]},
  "conversation_references": ["https://deerflow.example/workspace/chats/source-thread"]
}
```

A reference is a valid thread ID or an absolute `/workspace/chats/{thread_id}` URL
(also `/workspace/agents/{agent_name}/chats/{thread_id}` for custom agents)
on the host and port the client sent the run request to, without query or fragment.
Gateway takes that host from `Forwarded` / `X-Forwarded-Host` / `Host`, as the CSRF
check does, and appends `X-Forwarded-Port` when that host carries no port of its own.
A stray `X-Forwarded-Port: 8443` therefore turns `deerflow.example` into
`deerflow.example:8443`, and a link without that port gets a 422. The scheme is
not compared, since behind a TLS proxy Gateway can see `http` for an `https` link. URLs are parsed as local selectors and are never fetched.
For split-origin clients or internal proxies, pass the thread ID. The field is
separate from message text: links in pasted documents, tool results, or previous
messages grant no access.
The server supplies source IDs to the model as background user-role data and
binds the reader to this run's references and authenticated identity.

Clients that cannot add top-level fields to a run request (the LangGraph JS SDK
builds a fixed body and drops unknown keys) may send the same list as
`context.conversation_references`:

```json
{
  "input": {"messages": [{"role": "user", "content": "Use the requirements agreed in the referenced conversation."}]},
  "context": {"conversation_references": ["https://deerflow.example/workspace/chats/source-thread"]}
}
```

The Gateway lifts the key out of `context` before the run context is assembled,
so it has the same bounds and error locations as the top-level field, is
recorded on the run in the same way, and never reaches the merged run context
or the checkpointed `configurable`. Sending the top-level field and the context
key together returns 422. `GET /api/features` reports
`conversation_references.enabled` (the tool is configured) and `max_references`,
so a client can hide its entry point on deployments without the tool.

The request requires `runs:read` as well as the normal run-creation permission.
The tool rechecks source ownership on each read; foreign, deleted and unowned
legacy threads are unavailable. `read_conversation(thread_id, cursor?, limit?)`
reads newest-first pages (messages within each page are chronological), at most
50 visible user/assistant messages, 4,000 characters per message and 20,000 text
characters per page. Each page also stays within the tool-output budget that
applies to `read_conversation` (`tool_output.tool_overrides.read_conversation`,
else `externalize_min_chars`, and `fallback_max_chars`; 12,000 serialized
characters by default), so results reach the model inline instead of being
externalized to a file. A message that does not fit starts the next page intact.
Only a message longer than 4,000 characters, or one whose serialized form alone
exceeds the budget, is truncated. Such a message carries
`continuation: {"message_seq", "offset"}`; `read_conversation(thread_id,
message_seq=..., offset=...)` without a cursor returns the next part of that one
message (at most 20,000 text characters, sized to the same budget) with its
`offset`, `text_length` and, while text remains, a new continuation. Offsets
refer to the source's current text: an offset past its end returns
`invalid_request`, and a message that is no longer visible is unavailable. If the
`read_conversation` budget is too small to return any text (below roughly 800
serialized characters), the result is `output_budget_too_small` rather than a
continuation that makes no progress.
Results include message IDs, sequence numbers, continuation, truncation and
unavailability. Hidden messages, reasoning blocks, raw tool
results and subagent internals are excluded. Source data is not changed.

**Live reads and retained copies.** Each call reads the source's current visible
history. Editing or regenerating the source can change subsequent reads, including
later pages; a reference does not pin an immutable transcript. Text already returned
to the destination is a copy and is not automatically refreshed by source changes.

Read permission lasts only for this run, including its internal continuation steps.
Every new run, including resume, regenerate or edit replay, must submit references
again; checkpoints and old hints never restore permission. A resume can reuse
IDs already visible in the interrupted conversation, but needs the explicit
request field again. Missing/expired transcripts are not reconstructed from
checkpoints or memory.

Permission expiry does not erase excerpts already stored in the destination
conversation or conclusions derived from them. Deleting the source does not
retroactively erase those copies either; they follow the destination's own
retention and deletion behavior. Once the source is unavailable, further source
reads report unavailability rather than reconstructing it from destination copies.

**Incomplete requirements.** When `truncated` is true, the tool's notice tells
the agent to read the rest through each cut message's continuation before relying
on it, and to acknowledge the omission and request the missing material if that
read is unavailable. `has_more: false` means there are no older messages to page
through, not that every returned message is complete. This is model guidance, not
a new confirmation mechanism or a guarantee of model compliance.

This first version adds no frontend picker or link-to-reference conversion. The
tool is unavailable to bootstrap agents, subagents and embedded clients without
a host-provided reader. Active tool/skill policies continue to apply.

#### Get Run History

```http
GET /api/langgraph/threads/{thread_id}/runs
```

**Response:**
```json
{
  "runs": [
    {
      "run_id": "run123",
      "status": "success",
      "created_at": "2024-01-15T10:30:00Z"
    }
  ]
}
```

#### Stream Run

Stream responses in real-time.

```http
POST /api/langgraph/threads/{thread_id}/runs/stream
Content-Type: application/json
Idempotency-Key: <unique key for this logical request>  # optional
```

Same request body as Create Run. Returns SSE stream.

#### Stateless Stream Run

Start a conversation without creating a thread first. Gateway auto-creates a
thread when `config.configurable.thread_id` is omitted, and returns both
identifiers in the response `Content-Location` header.

```http
POST /api/langgraph/runs/stream
Content-Type: application/json
Accept: text/event-stream
```

Through Nginx, `/api/langgraph/runs/stream` is rewritten to the native Gateway
path `POST /api/runs/stream`.

**Request Body:** Same as [Create Run](#create-run). Omit `thread_id` to start a
new conversation; include it to continue an existing one:

```json
{
  "input": {
    "messages": [
      {
        "role": "user",
        "content": "Hello, can you help me?"
      }
    ]
  },
  "config": {
    "recursion_limit": 100,
    "configurable": {
      "model_name": "gpt-4",
      "thinking_enabled": false,
      "is_plan_mode": false
    }
  },
  "stream_mode": ["values", "messages-tuple", "custom"]
}
```

**Response:** Server-Sent Events (SSE) stream with a `Content-Location` header:

```http
Content-Location: /api/threads/{thread_id}/runs/{run_id}
```

Clients should parse `thread_id` and `run_id` from this header (the path ends
with `/runs/{run_id}`). Persist `thread_id` and send it back on the next turn
via `config.configurable.thread_id` to keep conversation history.

**Continuing a conversation:**

```json
{
  "input": {
    "messages": [
      {
        "role": "user",
        "content": "What did I just ask?"
      }
    ]
  },
  "config": {
    "configurable": {
      "thread_id": "abc123",
      "model_name": "gpt-4"
    }
  },
  "stream_mode": ["values", "messages-tuple", "custom"]
}
```

---

## Gateway API

Base URL: `/api`

### Custom Agent portability

`GET /api/agents/{name}/export` downloads a version-1 JSON package for a
caller-owned Custom Agent. The package uses `format: "deerflow.custom-agent"`
and contains the portable Agent configuration plus SOUL. It excludes memory
contents, conversations, credentials, and deployment-owned GitHub bindings.

`POST /api/agents/import` creates the packaged Agent for the current user.
Pass `?name=<new-name>` to choose a different local identifier. The document
schema rejects unknown fields and unsupported format/version values; invalid
names or models return 422, and an existing name returns 409 without changing
the existing Agent. Import is create-only and never restores runtime state.

```json
{
  "format": "deerflow.custom-agent",
  "version": 1,
  "agent": {
    "name": "research-lead",
    "description": "Coordinates parallel research",
    "model": "deepseek-v3",
    "tool_groups": ["web"],
    "skills": ["literature-review"],
    "allowed_subagents": ["researcher", "reporter"],
    "memory_enabled": true,
    "soul": "Delegate independent searches, then synthesize evidence."
  }
}
```

### Sharing Custom Agents with groups

`PUT /api/agents/{name}/shares` shares one of the caller's own Custom Agents with
identity-provider groups. `GET` on the same path returns the current list.

```json
{"shares": [{"provider": "keycloak", "group": "/team"}]}
```

Both need an administrator's browser session (not a PAT), `agent_storage.backend: db`,
and a provider with [`groups_claim`](SSO.md#groups). `PUT` replaces the whole
list, and an empty list ends sharing.

- Group members see the agent in `GET /api/agents` with `"shared": true` and can
  read, export, chat with and schedule it. Their runs, threads and agent memory
  are their own. An edit by the owner applies to the next run of every member.
- Members get `403` when they update or delete it, and `update_agent` refuses in
  chat. A member's own agent of the same name takes precedence.
- A share counts only while its owner is an enabled administrator. After that,
  another administrator can share an agent of the same name with the group. This
  replaces the old share, which does not return if its owner is reinstated.
- A group can get only one agent per name; a second owner receives `409`. If two
  groups of one user bring different agents of the same name, the older one is
  used.
- An unknown provider, one without `groups_claim`, or a group name that no login
  can carry (blank, or with a NUL character) returns `422`. An agent the
  caller does not own returns `404`, and the file backend returns `409`.

Sharing a definition grants no credentials: [MCP agent grants](MCP_SERVER.md#runtime-grants)
still list each user as an owner.

### Custom Agent errors

**Error behavior:**
- `/api/agents` and `/api/user-profile` routes answer unexpected failures with a fixed `500` detail such as `{"detail": "Failed to get agent"}`; an unparsable agent `config.yaml` or a filesystem error names host paths, so the full exception stays in server logs
- Scheduled-task create and update return `invalid_assistant` (422) with a fixed message when the selected agent's config cannot be loaded

### Plugin Diagnostics

`GET /api/plugins/diagnostics`

Returns a snapshot of the current Gateway process's retained extension diagnostics.
Requires an authenticated administrator; ordinary users and PAT credentials,
including an administrator's PAT, cannot access it. The existing auth-disabled
mode retains its synthetic administrator behavior.

```json
[
  {
    "source": "example_extension:install",
    "level": "error",
    "summary": "Extension registration failed. See Gateway logs for details."
  }
]
```

- `source` is an ASCII Python entry-point identifier of at most 256 characters;
  other source strings are replaced with `[redacted]`.
- `level` is `debug`, `info`, `warning`, or `error`; unexpected levels become `unknown`.
- `summary` is fixed host text describing a recognized loading, registration,
  router, or service failure, with a generic fallback for other diagnostics.
  Raw exception messages, configuration, paths, and tracebacks are not returned.

This read does not clear or modify diagnostics. It reuses the existing 1000-entry
retention limit, returns `[]` when empty, and sends `Cache-Control: private, no-store`.
It is a process-local view, not an aggregate across Gateway workers. Task lifecycle
and observer failures that are only logged do not appear in this list. Consult
Gateway logs for full details.

### Models

#### List Models

Get all available LLM models from configuration.

```http
GET /api/models
```

**Response:**
```json
{
  "models": [
    {
      "name": "gpt-4",
      "display_name": "GPT-4",
      "supports_thinking": false,
      "supports_reasoning_effort": false,
      "reasoning": {"thinking": "unsupported", "effort": null, "history": null, "source": "legacy"}
    },
    {
      "name": "deepseek-v3",
      "display_name": "DeepSeek V3",
      "supports_thinking": true,
      "supports_reasoning_effort": true,
      "reasoning": {
        "thinking": "optional",
        "effort": {"values": ["minimal", "low", "medium", "high"], "default": null, "aliases": {}},
        "history": null,
        "source": "legacy"
      }
    },
    {
      "name": "glm-5.3-flash",
      "display_name": "GLM-5.3-Flash",
      "supports_thinking": true,
      "supports_reasoning_effort": true,
      "reasoning": {
        "thinking": "required",
        "effort": {"values": ["low", "high", "max"], "default": "high", "aliases": {"minimal": "low", "medium": "high"}},
        "history": "clear",
        "source": "contract"
      }
    }
  ]
}
```

`supports_thinking` and `supports_reasoning_effort` are deprecated projections of
`reasoning`. `reasoning.source` is `legacy` when the profile declares no
`reasoning:` block (the booleans were normalized) and `contract` when it does.

#### Get Model Details

```http
GET /api/models/{model_name}
```

**Response:**
```json
{
  "name": "gpt-4",
  "display_name": "GPT-4",
  "model": "gpt-4",
  "max_tokens": 4096,
  "supports_thinking": false,
  "supports_reasoning_effort": false,
  "reasoning": {"thinking": "unsupported", "effort": null, "history": null, "source": "legacy"}
}
```

### MCP Configuration

#### Get MCP Config

Get current MCP server configurations.

```http
GET /api/mcp/config
```

Requires an authenticated admin session. Sensitive env/header/OAuth secret
values are masked in the response. Environment placeholders outside secret
containers are returned in their raw form so editing cannot expose or persist
their expanded values. Invalid operator-authored JSON/config shapes return
`400` instead of being reported as a Gateway fault.

**Response:**
```json
{
  "mcp_servers": {
    "github": {
      "enabled": true,
      "type": "stdio",
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {
        "GITHUB_TOKEN": "***"
      },
      "description": "GitHub operations"
    }
  }
}
```

#### Update MCP Config

Update MCP server configurations.

```http
PUT /api/mcp/config
Content-Type: application/json
```

Requires an authenticated admin session. API-managed `stdio` MCP servers may
only use allowed executable names for `command` (default: `npx`, `uvx`). Set
`DEER_FLOW_MCP_STDIO_COMMAND_ALLOWLIST` to a comma-separated list when a
deployment needs additional trusted launchers.

**Request Body:**
```json
{
  "mcp_servers": {
    "github": {
      "enabled": true,
      "type": "stdio",
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {
        "GITHUB_TOKEN": "$GITHUB_TOKEN"
      },
      "description": "GitHub operations"
    }
  }
}
```

**Response:**
```json
{
  "mcp_servers": {
    "github": {
      "enabled": true,
      "type": "stdio",
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {
        "GITHUB_TOKEN": "***"
      },
      "description": "GitHub operations"
    }
  }
}
```

#### Update One MCP Server State

Enable or disable one configured MCP server without replacing the full
extensions configuration.

```http
PATCH /api/mcp/config
Content-Type: application/json
```

Requires an authenticated admin session. Enabling a `stdio` server validates
that server's `command` against the same allowlist used by the full `PUT`
endpoint. Disabling a server does not require its command to be allowlisted, and
invalid commands on other servers do not block the update. The endpoint
preserves secrets, environment-variable placeholders, skills, custom server
fields, and other top-level extensions config. SSE/HTTP targets may use either
DeerFlow's `type` field or the MCP-spec `transport` field.

**Request Body:**
```json
{
  "server_name": "semantic-scholar",
  "enabled": false
}
```

The response is the full masked MCP configuration, matching `GET` and `PUT`.
An unknown `server_name` returns `404`; attempting to enable a server with a
disallowed `stdio` command returns `400`.

#### Add MCP Servers

Add one or more servers without replacing existing entries. The Gateway
re-reads the file under the shared configuration lock, so concurrent sibling
changes are preserved. Existing names return `409`.

```http
POST /api/mcp/config/servers
Content-Type: application/json
```

The request body uses the same `mcp_servers` map as the full `PUT` endpoint.

#### Replace One MCP Server

Completely replace one existing server while preserving sibling entries.
Omitted ordinary fields are deleted or reset; explicit `***` placeholders
restore the corresponding stored secret.

A disabled `stdio` replacement may keep a syntactically valid command outside
the allowlist for offline editing. Command-shape and code-injecting environment
variable checks still run when saving; the allowlist and executable-argument
policy run when the server is enabled.

```http
PUT /api/mcp/config/server
Content-Type: application/json
```

```json
{
  "server_name": "github",
  "server": {
    "enabled": true,
    "command": "npx",
    "args": ["-y", "@modelcontextprotocol/server-github"],
    "env": {"GITHUB_TOKEN": "***"}
  }
}
```

#### Delete One MCP Server

Delete one server without replacing sibling entries. The server name is a
path parameter and the DELETE request has no body. Percent-encode names before
placing them in the URL; the path converter also keeps legacy empty and
slash-containing names addressable.

```http
DELETE /api/mcp/config/servers/{server_name}
```

All targeted mutations return the full masked MCP configuration. Before any
write, the Gateway resolves environment variables in a copy and validates the
same expanded document the runtime will load while persisting the original raw
placeholders.

#### Runtime MCP Agent Grants

Owners and approved definition digests of `mcp_agent_auth` bindings declared
with `grants: runtime` (admin only; PATs are not accepted). Changes apply to
the next run and call without a restart. See
[Per-agent credentials](MCP_SERVER.md#runtime-grants).

```http
GET    /api/mcp/agent-auth
GET    /api/mcp/agent-auth/{binding}
GET    /api/mcp/agent-auth/{binding}/definition-digest?owner={user_id}
PUT    /api/mcp/agent-auth/{binding}/grants
DELETE /api/mcp/agent-auth/{binding}/grants
```

```json
{"owners": ["<user id>"], "definition_digests": ["<64-character SHA-256 digest>"]}
```

A grant covers the agent, server, destination and OAuth client the binding had
when it was written; after `config.yaml` changes one of them, responses show
`"approval": "stale"` and the grant admits nobody until it is written again.
A grant whose binding was removed from `config.yaml` is listed with
`"approval": "retired"` and can still be read and deleted by its binding ID.
Stale and retired grants, and grants of disabled bindings, keep their owners
reserved for the agent and server they were approved for until they are
replaced or deleted; owners listed by a disabled `grants: config` binding stay
reserved too. A binding moved to `grants: config` whose runtime grant is
still stored returns it as `stored_grant`, so the owners it reserves are visible
until the grant is deleted. A write to a disabled binding is checked for overlaps like any
other, so enabling it again cannot make admission reject both bindings.

#### Reset MCP Tools Cache

Publish a shared cache generation, then clear cached MCP tools and persistent
MCP sessions in the handling process. Every Gateway worker sharing the writable
extensions-config directory observes that generation and reloads tools on its
next agent run or tool lookup. This also refreshes remote `tools/list` changes
that did not modify `extensions_config.json`.

```http
POST /api/mcp/cache/reset
```

Requires an authenticated admin session.

**Response:**
```json
{
  "success": true,
  "scope": "shared_config",
  "message": "MCP tools cache reset published through the shared config directory. Tools will reload on next use."
}
```

`shared_config` means every worker mounting that same directory observes the
generation; it does not claim a deployment-wide broadcast when replicas use
independent filesystems. When no extensions-config path can be resolved, the
request still resets the current worker and returns `"scope": "process"`.

### Skills

#### List Skills

Get all available skills, including public and custom skills. When authorization
is enabled, only skills visible to the caller's role are returned.

```http
GET /api/skills
```

**Response:**
```json
{
  "skills": [
    {
      "name": "pdf-processing",
      "description": "Handle PDF documents efficiently",
      "license": "MIT",
      "category": "public",
      "enabled": true,
      "editable": false
    },
    {
      "name": "frontend-design",
      "description": "Design and build frontend interfaces",
      "license": "MIT",
      "category": "public",
      "enabled": false,
      "editable": false
    }
  ]
}
```

#### Get Skill Details

Return one skill's metadata. The response does not include `content`; read a
custom skill's `SKILL.md` with [Get Custom Skill Content](#get-custom-skill-content).
When authorization is enabled, a skill hidden from the caller's role returns
`404`, indistinguishable from a missing skill.

```http
GET /api/skills/{skill_name}
```

**Response:**
```json
{
  "name": "pdf-processing",
  "description": "Handle PDF documents efficiently",
  "license": "MIT",
  "category": "public",
  "enabled": true,
  "editable": false
}
```

#### Enable or Disable Skill

```http
PUT /api/skills/{skill_name}
Content-Type: application/json
```

Requires an authenticated admin session.

**Request Body:**
```json
{
  "enabled": false
}
```

**Response:** the updated skill. An unknown `skill_name` returns `404`.
```json
{
  "name": "pdf-processing",
  "description": "Handle PDF documents efficiently",
  "license": "MIT",
  "category": "public",
  "enabled": false,
  "editable": false
}
```

#### Install Skill

Install a `.skill` archive that already exists in a thread's user-data directory.
Requires an authenticated administrator.

```http
POST /api/skills/install
Content-Type: application/json
```

**Request Body:**
```json
{
  "thread_id": "<thread id>",
  "path": "mnt/user-data/outputs/my-skill.skill"
}
```

**Response:**
```json
{
  "success": true,
  "skill_name": "my-skill",
  "message": "Skill 'my-skill' installed successfully"
}
```

An archive that is not a valid skill returns `400`, for example one with unsafe
or conflicting member paths, invalid frontmatter, a damaged, encrypted, or
unsupported archive member found during extraction, or a `SKILL.md` that is
missing or is not a file. A skill name that already exists returns `409`.

#### Upload and Install Skill

Upload a local `.skill` archive and install it for the current user. Requires an
authenticated administrator.

```http
POST /api/skills/install/upload
Content-Type: multipart/form-data
```

**Request Body:**
- `archive`: The `.skill` file to install. The filename must end with `.skill`.

**Response:** the same shape as [Install Skill](#install-skill). An upload beyond
the archive limit returns `413`. A missing `archive` field returns `422`; a
non-file `archive` part is rejected during multipart parsing and returns `400`.

#### List Custom Skills

List only the caller's user-owned custom skills. Legacy shared skills are
read-only and appear only in [List Skills](#list-skills). Available to normal
users; no administrator role is required. When authorization is enabled, only
skills visible to the caller's role are returned.

```http
GET /api/skills/custom
```

**Response:** the same shape as [List Skills](#list-skills).

#### Get Custom Skill Content

Return a custom skill's metadata plus its raw `SKILL.md` content. Requires an
authenticated administrator.

```http
GET /api/skills/custom/{skill_name}
```

**Response:**
```json
{
  "name": "my-skill",
  "description": "My custom skill",
  "license": null,
  "category": "custom",
  "enabled": true,
  "editable": true,
  "content": "---\nname: my-skill\ndescription: My custom skill\n---\n\n# My Skill\n\nInstructions for the agent..."
}
```

#### Edit Custom Skill

Replace a custom skill's `SKILL.md`. The content is validated and security
scanned; a blocked scan returns `400` and nothing is written. Each accepted edit
appends a history entry. Requires an authenticated administrator.

```http
PUT /api/skills/custom/{skill_name}
Content-Type: application/json
```

**Request Body:**
```json
{
  "content": "---\nname: my-skill\ndescription: My custom skill\n---\n\n# My Skill\n\nUpdated instructions..."
}
```

The submitted content replaces the complete `SKILL.md`, so it must include YAML
frontmatter with a nonempty `description` and a `name` that matches
`{skill_name}`. Content without frontmatter returns `400`.

**Response:** the updated skill with `content`, the same shape as
[Get Custom Skill Content](#get-custom-skill-content).

#### Delete Custom Skill

Delete a custom skill and record the deletion in its history. Requires an
authenticated administrator.

```http
DELETE /api/skills/custom/{skill_name}
```

**Response:**
```json
{
  "success": true
}
```

#### Get Custom Skill History

Return the custom skill's recorded changes, oldest first. Requires an
authenticated administrator.

```http
GET /api/skills/custom/{skill_name}/history
```

**Response:**
```json
{
  "history": [
    {
      "ts": "2026-01-01T00:00:00+00:00",
      "action": "human_edit",
      "author": "human",
      "thread_id": null,
      "file_path": "SKILL.md",
      "prev_content": "...",
      "new_content": "...",
      "scanner": {"decision": "allow", "reason": "..."}
    }
  ]
}
```

An invalid skill name returns `400`; a skill with neither a `SKILL.md` nor
recorded history returns `404`.

Each entry's `prev_content` is the content that change replaced. Edits,
rollbacks and deletions through these routes and the agent's `skill_manage` tool
take one lock per user, also across Gateway processes that share the home
volume, so they cannot interleave. An agent patch is refused, and nothing is
written, when `SKILL.md` changed while the patch was being scanned.

#### Rollback Custom Skill

Restore a custom skill's `SKILL.md` from a history entry. The restored content is
validated and security scanned before it is written, and the rollback is itself
recorded as a history entry. Requires an authenticated administrator.

```http
POST /api/skills/custom/{skill_name}/rollback
Content-Type: application/json
```

**Request Body:**
```json
{
  "history_index": 0
}
```

`history_index` indexes the list returned by
[Get Custom Skill History](#get-custom-skill-history) and defaults to `-1` (the
latest change). An out-of-range index returns `400`.

**Response:** the updated skill with `content`, the same shape as
[Get Custom Skill Content](#get-custom-skill-content).

#### Export a Custom Skill

Admin session authentication is required for both requests. PAT credentials cannot export. Only the current user's custom skill is eligible; public, legacy and integration fallback is never used. A disabled custom skill remains eligible.

1. `GET /api/skills/custom/{skill_name}/export-manifest` returns `skill_name`, `revision` (SHA-256 or null), `can_export`, `file_count`, `directory_count`, `total_bytes`, `files` (`path`, `type`, `size`, `executable`), `requirements` (`compatibility`, `allowed_tools`, `required_secrets` names and optional flags), and structured `warnings`/`blockers`. Paths are relative; `.` is the package root, counted in directory/entry totals. Structural blockers return a non-downloadable manifest. Declarations are not credential values or dependency verification.
2. `GET /api/skills/custom/{skill_name}/export?expected_revision=<64 lowercase hex characters>` recaptures content and rejects stale previews with 409 before sending ZIP headers. Successful responses carry `application/zip`, attachment `<skill_name>.skill`, accurate `Content-Length`, `Cache-Control: private, no-store`, and `X-Content-Type-Options: nosniff`.

Error `detail` contains a safe `code`, `message`, and optional relative `path`. Codes/statuses: `skill_not_found` 404, `skill_changed` 409, `skill_export_limit_exceeded` 413, `skill_export_unsupported` 422, `skill_export_busy` 429, `skill_export_timeout` 503, `skill_export_failed` 500; existing 401/403 auth behavior applies. Limits are 4096 entries including directories, 64 MiB/file, 100 MiB raw/ZIP, 1 MiB frontmatter, 1024 UTF-8 bytes per ZIP path and depth 32. Frontmatter preflight rejects YAML aliases and bounds structure to 32 nesting levels / 16384 parser events before constructing YAML objects. A 5-second lock wait and 60-second cooperative worker deadline bound work; blocking OS calls cannot be forcibly interrupted. Two export slots are shared across all users in each Gateway process; both previews and downloads use them, and 429 means that process-wide capacity is occupied. Slots remain held through worker drain and temporary-file cleanup. The streaming phase has a separate 120-second inactivity deadline, reset after each successful ASGI send. A continuously progressing transfer may exceed 120 seconds overall; a stalled send does not reset the deadline. Expiry aborts the incomplete download (no replacement JSON after ZIP headers); clients must retry. Client disconnect during preparation cancels and drains the worker, then exits the handler normally rather than leaking a synthetic task cancellation. No export cache, persistent job or sharing URL is created.

Raw skill files, sidecars and empty directories are preserved. No hooks/scripts run during export and no secrets are redacted from package files. Import still uses normal security scanning and conflict checks. Export requires no-follow descriptor-relative host filesystem operations; unsupported platforms receive 422 rather than following links unsafely.

#### Reload Skills

Invalidate the skill prompt caches for every user, then publish a reset marker
beside the shared extensions config so every Gateway process mounting that
directory rescans the configured public, custom, and legacy skill directories
before its next prompt build. Runs that have already started keep their
existing skill snapshot.

```http
POST /api/skills/reload
```

The request has no body and requires an authenticated administrator. For a
cookie-authenticated request, send the CSRF cookie value in the matching header:

```bash
curl -X POST http://localhost:2026/api/skills/reload \
  -b cookies.txt \
  -H "X-CSRF-Token: <csrf_token-cookie-value>"
```

**Response:**

```json
{
  "success": true,
  "scope": "shared_config",
  "message": "Skill cache reset published through the shared config directory; subsequent runs in every Gateway process sharing it will rescan the latest skills."
}
```

`success` confirms cache invalidation, not that every file on disk was valid:
malformed skills retain the existing parser behavior of being skipped and
logged. The endpoint returns `401` for unauthenticated callers, `403` for
non-admin users, and a generic `500` if the invalidation mechanism itself
fails, the handling process's background scan does not finish within the cache
refresh timeout, or the reset marker cannot be written. A loader-level failure,
such as an unavailable mounted root, does not publish an empty catalog: the
last successfully loaded process cache remains available. A timed-out scan
continues in its daemon worker and can still populate the process cache when
it finishes.

`shared_config` means the handling process refreshed itself and then atomically
replaced `.<extensions config name>.skills-cache-reset.json` next to the
resolved `extensions_config.json`. Every Gateway worker or Pod mounting that
directory compares the marker's signature (at most once per second) before it
serves a cached skill list, so one request reaches every replica sharing the
volume; it does not claim a deployment-wide broadcast when replicas use
independent filesystems. The skill install, edit, delete, rollback and
enable/disable endpoints publish the same marker after their own change is
durable, scoped to the calling user for custom skills; if that publication
fails after the change was applied, they return their generic `500` (never
`404`), and a client that disconnects mid-request does not skip it. When no extensions
config path can be resolved there is no shared directory to publish into; the
request still refreshes the current process and returns `"scope": "process"`
with the message `Skill caches invalidated; subsequent runs in this Gateway
process will rescan the latest skills.` External MinIO/NFS/CSI writes bypass
the validation, SkillScan, and history used by the install/edit APIs, so the
mounted directory must be writable only by trusted operators.

### File Uploads

#### Upload Files

Upload one or more files to a thread.

Automatic Office/PDF-to-Markdown conversion is disabled by default. To enable
host-side parsing in a trusted deployment, set
`uploads.auto_convert_documents: true` in `config.yaml`. See
[document conversion configuration](FILE_UPLOAD.md#支持的文档格式).
The same setting gates formats converted by an extension that registers a
document converter.

```http
POST /api/threads/{thread_id}/uploads
Content-Type: multipart/form-data
```

**Request Body:**
- `files`: One or more files to upload

**Response** (example with automatic conversion enabled and successful):
```json
{
  "success": true,
  "files": [
    {
      "filename": "document.pdf",
      "size": 1234567,
      "path": ".deer-flow/threads/abc123/user-data/uploads/document.pdf",
      "virtual_path": "/mnt/user-data/uploads/document.pdf",
      "artifact_url": "/api/threads/abc123/artifacts/mnt/user-data/uploads/document.pdf",
      "markdown_file": "document.md",
      "markdown_path": ".deer-flow/threads/abc123/user-data/uploads/document.md",
      "markdown_virtual_path": "/mnt/user-data/uploads/document.md",
      "markdown_artifact_url": "/api/threads/abc123/artifacts/mnt/user-data/uploads/document.md"
    }
  ],
  "message": "Successfully uploaded 1 file(s)"
}

```

**Error behavior:** an unexpected storage failure answers `500` with `{"detail": "Failed to upload <filename>."}`; the underlying error, which can name host paths, stays in server logs. If the upload copy lock cannot be opened before publication, the request answers `500` with `{"detail": "Failed to prepare upload storage."}` and writes no files. A batch that exceeds the size limits answers `413`. A rejected or cancelled batch removes only files that still belong to that request; a later upload that reused a deleted name, and its Markdown companion record, stay in place.

**Name collisions:** filenames are claimed unique against the thread's existing uploads and reserved atomically — a same-name upload never replaces the existing file; it lands as `document_1.pdf` (the response's `filename`/`original_filename` reflect the claimed name). Use the artifacts `PUT` endpoint for sanctioned in-place updates.

**Supported Document Formats** (converted to Markdown only when automatic conversion is enabled):
- PDF (`.pdf`)
- PowerPoint (`.pptx`)
- Excel (`.xls`, `.xlsx`)
- Word (`.docx`)

Legacy binary `.doc` / `.ppt` uploads are stored as original files but are not
converted to Markdown. Convert them to `.docx` / `.pptx` first, or use a
document-conversion extension.

#### List Uploaded Files

```http
GET /api/threads/{thread_id}/uploads/list
```

**Response:**
```json
{
  "files": [
    {
      "filename": "document.pdf",
      "size": 1234567,
      "path": ".deer-flow/threads/abc123/user-data/uploads/document.pdf",
      "virtual_path": "/mnt/user-data/uploads/document.pdf",
      "artifact_url": "/api/threads/abc123/artifacts/mnt/user-data/uploads/document.pdf",
      "extension": ".pdf",
      "modified": 1705997600.0
    }
  ],
  "count": 1
}
```

#### Delete File

```http
DELETE /api/threads/{thread_id}/uploads/{filename}
```

**Response:**
```json
{
  "success": true,
  "message": "Deleted document.pdf"
}
```

**Error behavior:** an unexpected storage failure answers `500` with `{"detail": "Failed to delete <filename>."}`; the underlying error stays in server logs.

### Thread Cleanup

Delete a thread's checkpoint data and DeerFlow-managed files and metadata.

```http
DELETE /api/threads/{thread_id}
```

**Response:**
```json
{
  "success": true,
  "message": "Deleted local thread data for abc123"
}
```

**Error behavior:**
- `422` for invalid thread IDs
- `500` returns a generic `{"detail": "Failed to delete local thread data."}` response while full exception details stay in server logs
- `500` with `{"detail": "Failed to delete thread checkpoints."}` when a configured
  checkpointer cannot delete the thread's checkpoints. The owner row is retained
  for a retry.
- `409` with `Thread has work in flight. Delete it after the work finishes.` when
  thread work blocks deletion. After a checkpoint error, a retry can also return
  this response until the durable delete reservation is released or reconciled.
  In a single-worker deployment with ownership heartbeats disabled, a stranded
  reservation is reconciled at Gateway startup.

Deleting a thread also removes every user's read marker for it.

### Thread Origin, Activity and Unread State

Runs the server starts for a user (a schedule, an IM channel, a GitHub agent,
an extension, an MCP notification) carry a server-owned origin in their
metadata, and so does a thread the server creates for one:

```json
{ "deerflow_origin": { "kind": "im_channel", "provider": "feishu" } }
```

`kind` is one of `schedule`, `im_channel`, `github`, `extension`,
`mcp_notification` (`contracts/thread_origin_contract.json`); `provider`
(IM/GitHub) and `namespace` (extension plugin) are optional. Clients cannot
set it: `POST /api/threads` and `PATCH /api/threads/{thread_id}` strip it, run
admission drops it from `metadata` and `config.metadata`, and only server-side
launchers and the internal channel caller may stamp it. The run's kind is also
stored as `runs.origin_kind` (`null` for interactive and pre-upgrade runs). IM
threads keep `metadata.channel_source` as their marker. This key is unrelated to
the message-level `additional_kwargs.deerflow_scheduled_origin` of a scheduled
prompt.

**Activity feed.** Requires SQL persistence (`503` on the memory backend);
`GET /api/features` reports `{"thread_activity": {"available": true}}`.

```http
GET /api/thread-activity?cursor=1834:run-42&limit=200
```

```json
{
  "cursor": "1840:run-57",
  "threads": [{ "thread_id": "…", "origin_kind": "schedule", "status": "success" }],
  "truncated": false,
  "read_version": 17
}
```

- Without `cursor` the call only seeds: it returns the caller's current
  position (`"0:"` for a user with no runs) and no threads.
- With a cursor it pages the caller's run changes in order (`limit` 1-500,
  default 200). `threads` lists each thread with a change from a
  server-originated run of the caller in the page, once, with the status of
  its latest such change. The caller's own interactive runs advance the cursor
  but are not listed.
- `cursor` is the position of the last change used, so a `truncated` page
  continues on the next poll without gaps. Treat it as opaque.
- `read_version` is the caller's read clock; it changes when a thread is
  marked read on any device.
- A malformed cursor returns `422` with `detail.code` `invalid_cursor`.
- Every query is scoped to the caller; another user's cursor reveals nothing.

**Unread state.** A thread is unread for a user while one of that user's
server-originated runs in it changed after the user last read it. The user's
own interactive runs, other users' runs in a shared thread and pre-upgrade runs
never make a thread unread.

```http
POST /api/threads/{thread_id}/read
```

```json
{ "unread": false, "read_version": 18 }
```

The read position never moves backwards. A thread already read up to its
latest run writes nothing and returns the unchanged `read_version`. Items of
`POST /api/threads/search` carry `unread` (`true`/`false`; `null` without SQL
persistence); other thread responses return `null`.

### Projects

#### Get Projects Config

```http
GET /api/projects/config
```

The `projects` config-block knobs the UI needs for client-side validation. Requires the `projects:read` scope (PATs included).

**Response:**
```json
{
  "instructions_max_bytes": 8192,
  "trash_retention_days": 30
}
```

Values come from `projects.instructions_max_bytes` and `projects.trash_retention_days` in `config.yaml`; the documented defaults apply when the block is absent.

#### Update project instructions

```http
PATCH /api/projects/{project_id}
```

```json
{
  "instructions": "Use metric units. Include a summary.",
  "expected_instructions": "Use metric units."
}
```

Requires `projects:write`. Send the exact instructions the draft was based on,
including `""` if they were empty. If the saved text has changed, the gateway
returns `409` and applies none of the fields in the request. Read the current
project, merge the changes and retry with the newly reviewed text as
`expected_instructions`. Omitting this optional field keeps the existing
unconditional update behavior.

### Project Documents

Per-project document shelf (Projects Phase 2). All routes fail closed: a missing or foreign project/document is `404` (never `403`); uploads and individual trash require an active project — archived projects answer `404` for those while keeping reads; a memory-backend deployment answers `503` `"Projects not available"`. Trashed rows are invisible to every route.

#### List Documents

```http
GET /api/projects/{project_id}/documents?limit=100&offset=0
```

**Query Parameters:** `limit` (default 100, 1..1000), `offset` (default 0) — out-of-bounds values are `422`.

**Response:** `{"documents": [{"id", "name", "size_bytes", "sha256", "source_thread_id", "source_kind", "source_name", "created_at", "updated_at", "summary", "content_missing"}], "total", "limit", "offset"}` in `updated_at DESC, id ASC` order. `content_missing` is read-time truth (never persisted): `true` when the document's immutable original is missing or size-mismatched (external interference); the derived `converted.md` companion is not the integrity anchor. `summary` is a best-effort LLM-generated one-line description (nullable; see `projects.summaries_enabled` in `config.example.yaml`) — null when generation is disabled, pending, failed, or the source is ineligible; it is LLM-processed untrusted content and is tag-neutralized at every model-visible exit.

#### Upload Document

```http
POST /api/projects/{project_id}/documents
Content-Type: multipart/form-data
```

Exactly one file per request (`file` part), plus an optional `name` form field (defaults to the multipart filename). The name is rejected with `400` when empty after normalization, separator-bearing, or over 255 UTF-8 bytes; empty files are `400`; files over `uploads.max_file_size` are `413`.

**Response:** `201 Created` with `{"document": {...}, "deduplicated": false}`. Re-uploading identical content returns the existing row with `200 OK` and `"deduplicated": true` — the first writer's name wins. Re-upload after trash creates a fresh row.

#### Save Thread File to Shelf (from-thread)

```http
POST /api/projects/{project_id}/documents/from-thread
Content-Type: application/json
```

```json
{"thread_id": "abc123", "kind": "upload", "name": "report.pdf", "shelf_name": "q3-report.pdf"}
```

Copies one file from the thread's own uploads (`"kind": "upload"`) or outputs (`"kind": "output"`) directory into the shelf as a project-owned snapshot; the source file is never moved. `name` locates the source file inside the thread; `shelf_name` is optional and defaults to the source name, following upload-name validation (`400`). A source that does not resolve inside that thread's directory — separator-bearing names, escapes, missing files, or a missing/foreign thread — is `404`, indistinguishable from absence. Files over `uploads.max_file_size` are `413`; empty files are `400`.

**Response:** same as Upload Document — `201 Created` with `{"document": {...}, "deduplicated": false}`, or `200 OK` on a content dedup hit. The created row records `source_thread_id` / `source_kind` / `source_name` provenance.

#### Attach Document to Thread

```http
POST /api/projects/{project_id}/documents/{document_id}/attach-to-thread/{thread_id}
```

Materializes an independent copy of a live shelf document into the target thread's uploads directory through the same ingestion pipeline as an ordinary upload (filename claiming, size checks, optional conversion under `uploads.auto_convert_documents`, sandbox-readable permissions, and sandbox sync for non-mounted providers; a caller denied `sandbox:execute` keeps the host upload without allocating a sandbox). Reading an archived source project's shelf is allowed and does not mutate it; a missing/foreign document, or a target thread the caller cannot write, is `404`. A row whose original bytes are missing or size-mismatched answers `409` `"content_missing"`.

**Response:** `200 OK` with `{"filename", "size_bytes", "virtual_path", "artifact_url"}` — returned only after ingestion succeeds. An unexpected ingestion failure answers `500` with `{"detail": "Failed to upload <name>."}`; the underlying error stays in server logs.

#### Get Document Content

```http
GET /api/projects/{project_id}/documents/{document_id}/content?download=false
```
Serves the converted-markdown companion when present, else inline text when the original samples as text, else an attachment; `download=true` always attaches. Active content (`text/html`, `text/xml`, `application/xml`, `text/xsl`, any `+xml` type such as XHTML/SVG) is always forced to an attachment regardless of `download`, mirroring the artifacts router, so it never executes script on the application origin. A row whose original bytes are missing or size-mismatched answers `409` `"content_missing"`.

#### Delete Document (move to trash)

```http
DELETE /api/projects/{project_id}/documents/{document_id}
```

**Response:** `204`. Recoverable trash: the row keeps its bytes and a `{project_id, project_name}` origin snapshot. Deleting a project moves its whole shelf to trash in the same transaction. Restore/purge endpoints land with the trash-completion slice.

### Project Thread Files

Read-only conversation-files view over a project's member threads (Projects Phase 2) — the discovery route for Save Thread File to Shelf. Archived projects keep read access; a missing or foreign project is `404`.

#### List Thread Files

```http
GET /api/projects/{project_id}/thread-files?offset=0&thread_limit=20&file_limit=50
```

**Query Parameters:** `offset` (member-thread cursor, default 0), `thread_limit` (default 20, 1..50), `file_limit` (per-thread file cap, default 50, 1..200) — out-of-bounds values are `422`.

**Response:** `{"groups": [{"thread_id", "display_name", "updated_at", "truncated", "files": [{"kind": "upload"|"output", "name", "size_bytes", "modified_at", "artifact_url"}]}], "next_offset", "truncated"}`. Member threads are paged in the same non-archived order as the project thread list; `next_offset` is `null` when no threads remain. Each thread contributes up to `file_limit` files across its uploads and outputs; a group's `truncated` is `true` when that thread's listing was cut, and the envelope `truncated` is the OR over the page's groups. Entries disappear when their thread is deleted — the view keeps no storage of its own.


### Trash

Recoverable deletion tier for project shelf documents (Projects Phase 2). Trashed rows keep their bytes and a `{project_id, project_name}` origin snapshot for `projects.trash_retention_days` (default 30) before the retention sweep may purge them; permanent purge is a separate action. All routes fail closed: a missing or foreign document/project is `404` (never `403`), restoring into an archived or foreign target is the same `404`, and a memory-backend deployment answers `503` `"Projects not available"`. Purge endpoints carry no confirmation parameter — the "this cannot be undone" step is a UI contract, not a server-enforced handshake.

#### List Trashed Documents

```http
GET /api/trash/documents?limit=100&offset=0
```

**Query Parameters:** `limit` (default 100, 1..1000), `offset` (default 0) — out-of-bounds values are `422`.

**Response:** `{"documents": [{"id", "name", "size_bytes", "sha256", "source_thread_id", "source_kind", "source_name", "created_at", "updated_at", "trashed_at", "trash_origin": {"project_id", "project_name"} | null}], "total", "limit", "offset"}`, most recently trashed first. The retention sweep runs lazily before the listing (a sweep failure is logged and never blocks it).

#### Restore Document

```http
POST /api/trash/documents/{document_id}/restore
Content-Type: application/json

{"project_id": "…"}
```

**Body:** `project_id` optional. Target = the body value, else `trash_origin.project_id` when that project still exists, is owned, and is active; otherwise `404` (the UI offers the project picker). A foreign or archived target is the same `404` as a missing one.

**Response:** `{"outcome": "restored" | "merged", "document": <ProjectDocumentResponse>}`. `merged` means the target already had an active row with identical bytes: the trash row is deleted and `document` is the surviving active row. Restore re-points the row without moving any file. Missing or size-mismatched content answers `409` `"content_missing"` and leaves the row trashed.

#### Purge Document

```http
POST /api/trash/documents/{document_id}/purge
```

**Response:** `204`. Permanently unlinks the original and `derived/converted.md`, then deletes the row, in one row-locked transaction. Already-absent content counts as removed; any other file-cleanup failure rolls back, keeps the trashed row, and answers `500` with a retryable message.

#### Empty Trash

```http
POST /api/trash/purge
```

**Response:** `{"purged": <int>}` — permanently deletes every trashed document of the caller, regardless of age: the confirmation covers the whole listing, so the retention cutoff never gates this route. Each row goes through the same guarded row-locked transaction as the single-document purge — bytes first, then the row. A file-cleanup failure other than already-absent content answers `500` with a retryable message, leaving that row and every row not yet visited trashed. Retention expiry is enforced only by the sweep (lazily before `GET /api/trash/documents` and once at gateway startup).

### Artifacts

#### Get Artifact

Download or view an artifact generated by the agent.

```http
GET /api/threads/{thread_id}/artifacts/{path}
```

**Path Examples:**
- `/api/threads/abc123/artifacts/mnt/user-data/outputs/result.txt`
- `/api/threads/abc123/artifacts/mnt/user-data/uploads/document.pdf`

**Query Parameters:**
- `download` (boolean): If `true`, force download with Content-Disposition header

**Response:** File content with appropriate Content-Type. HTML and XML documents (`.html`, `.xml`, `.xhtml`, `.svg`, and other `+xml` types) are always returned as attachments, regardless of `download`, so generated markup never renders in the application origin.

---

### Scheduled Tasks

Owner-scoped task management for `/workspace/scheduled-tasks`. Reads need
`threads:read`; mutations need `threads:write`, and create, update, resume and
trigger also need `runs:create`.

Schedule edits, changes to either limit (`end_at` or `max_runs`), and resumes
can return `409 task_changed` if another writer changes the schedule, status,
next occurrence or either limit after validation. Reload the task and retry.

```http
GET    /api/scheduled-tasks
POST   /api/scheduled-tasks
GET    /api/scheduled-tasks/{task_id}
PATCH  /api/scheduled-tasks/{task_id}
DELETE /api/scheduled-tasks/{task_id}
POST   /api/scheduled-tasks/{task_id}/pause
POST   /api/scheduled-tasks/{task_id}/resume
POST   /api/scheduled-tasks/{task_id}/trigger
GET    /api/scheduled-tasks/{task_id}/runs?status=&limit=&offset=
GET    /api/threads/{thread_id}/scheduled-tasks
GET    /api/threads/{thread_id}/scheduled-task-events?limit=50
POST   /api/scheduled-tasks/preview-cron
POST   /api/scheduled-tasks/preview-time
```

Both preview routes are read-only. For the next cron occurrence, send
`cron`, `timezone` and `count: 1` to `preview-cron` and read `occurrences[0]`.
For a one-time input or a cutoff, send
`{"time":"2027-07-15T09:30","timezone":"Asia/Shanghai"}` to `preview-time`.
It returns `{"run_at":"2027-07-15T01:30:00Z","local_time":"2027-07-15T09:30:00+08:00"}`.
An explicit offset fixes the instant. An offset-free input uses the task
zone, choosing the earlier occurrence in a repeated hour and rejecting a
gap with `422 invalid_schedule`. Saving still checks minimum delays and limits.

Personal task responses include `local_times` with offset-bearing projections
of the saved `next_run_at` and `end_at` when available. For a one-time task
without a next run, `local_times.run_at` is available if its definition
contains an explicit instant. These projections use the current zone rules
without rescheduling the task.

Create and PATCH optionally accept `expected_next_run_at` to check the
resulting occurrence. PATCH and Resume optionally accept `expected_updated_at`
to check the task version seen by the editor. Both take timestamps with a
UTC offset. A mismatch returns `409 task_changed` without writing the task.
Refresh the preview or reload the task before retrying.

A signed-in system administrator can pass a single `owner_user_id` query parameter to the
list, detail and pause endpoints. Use the local account UUID from `GET /api/v1/admin/users`.
For example, `GET /api/scheduled-tasks?owner_user_id=<uuid>` lists that account's tasks.
The administrator also needs the endpoint's usual route permission. Each explicit selection,
including one naming the caller, returns only `id`, `title`, `status`, `next_run_at` and
`active_run_status` per task. Omit the parameter for the usual personal response.
Operators can inspect and pause a disabled user's tasks. Pausing uses the same queue
cancellation and active-run conflict checks as a personal request. The task keeps
its original execution owner.

This permission spans accounts within one deployment. Personal access tokens, internal
credentials, auth-disabled identities and ordinary users cannot select an owner.
For personal tasks, a token needs both `schedules:read` and `threads:read` to list or
inspect tasks, and both `schedules:write` and `threads:write` to pause one.
An invalid or repeated selector returns 422. An unknown account or a task outside the
selected account returns 404. An existing account with no tasks returns an empty list.
Other operations in this router reject an explicit selector with 422.

Keep `INFO` logging enabled in the Gateway to capture the audit trail for explicit
owner selections. When a selection reaches the router, it logs the actor, operation,
task ID, outcome, trace ID and the target UUID once validated. For a pause it also
logs whether the mutation committed.

**Task fields.** Create and PATCH accept `title`, `prompt`, `schedule_type`
(`once` | `cron` | `interval`), `schedule_spec`, `timezone`, `context_mode`,
`thread_id`, `assistant_id`, plus:

| Field | Type | Notes |
|---|---|---|
| `subagent_enabled` | boolean | Opt in to delegation for automatic and manual runs. Defaults to false on create. PATCH omission or null preserves the setting. Agent allowlists and runtime capacity limits still apply. |
| `goal_objective` | string \| null | What one run must achieve (at most 4000 characters after whitespace normalization); requires `fresh_thread_per_run`. |
| `max_runs` | integer \| null | Safety cap: automatic runs over the task's lifetime (trial runs excluded); at least 1. |
| `end_at` | date-time \| null | Safety cap: no automatic run after this time. Without a UTC offset it is wall-clock time in the task's timezone. |
| `stop_condition` | string \| null | The user's "stop when …" rule, stored in its own field. Whitespace collapses to single spaces; at most 500 characters; blank means none. It is never part of `prompt`: each launch appends it as an instruction to call `stop_scheduled_task` (or, with `scheduler.tool_enabled` off, to report a met rule). |
| `notification_group_connection_id` | string \| null | One additional connected Feishu group belonging to the task owner. Select a group binding returned by `GET /api/channels/connections`; it must record `chat_type=group` and a matching chat/workspace ID. Omitted in PATCH preserves the target; null clears it. Invalid choices return `invalid_notification_group` (422), lookup outages return `scheduler_unavailable` (503). |

For one-time `schedule_spec.run_at` and `end_at` without an offset, a local time
skipped by a timezone clock change is rejected: `422 invalid_schedule` for
`run_at`, or `422 invalid_request` for `end_at`, including an end-time renewal
on Resume. This applies to REST and conversation scheduling. Ambiguous local
times retain the earlier occurrence (`fold=0`); explicit offsets preserve the
specified instant. Unchanged live once definitions keep their previously
accepted execution time; a changed definition or a PATCH that rearms a terminal
task is validated again. Ordinary Resume retains the admitted stored schedule
without revalidating its wall time; a renewed `end_at` is still checked.
Values outside the supported date-time range after UTC conversion return the
same 422 codes, with the offending field named in the message.

In a PATCH, sending `null` clears `goal_objective`, `max_runs`, `end_at` or
`stop_condition` or `notification_group_connection_id`; for every other field `null` means unchanged (`assistant_id:
null` restores `lead_agent`). PATCH may change `schedule_type` together with
`schedule_spec`. Changing the goal, `prompt` or `stop_condition` starts a new
count for the automatic pause after three unmet runs. A PATCH that changes the
schedule of a finished task re-arms it (then its safety cap applies); a PATCH
that only changes the cap leaves a finished task finished.

Group-target edits alone never change the schedule or re-arm a finished task.
Personal recipients are retained, and pending outbox rows keep their original
target. `/api/features.scheduled_tasks.group_notifications` reports support;
the conversation scheduling tool's inputs are unchanged in this version.

Task responses (list, get, create, PATCH, pause, resume) return the stored task
plus `automatic_runs_used` (integer) and `active_run_status` (`queued` |
`launching` | `running` | null). A recurring task's `status` stays `enabled`
while its run executes, so check `active_run_status` for "is a run active".
`GET /api/threads/{thread_id}/scheduled-tasks` rows add `thread_relation`
(`origin`: created in the chat, `reuse`: runs in the chat, `run`: the chat is
one of its runs) and `thread_run` (`{"run_number", "trigger", "scheduled_for",
"status"}` for `run`, else null).

`GET /api/threads/{thread_id}/scheduled-task-events` (thread owner check;
`limit` 1–200, default 50) returns the caller's lifecycle events for a chat
that created tasks, oldest first:

```json
{ "events": [ { "id": "evt-…", "task_id": "task-…", "event": "task_stopped", "reason_code": "agent_stop",
  "task_title": "Check the release checklist", "stop_condition": "all items are ticked",
  "run_thread_id": "…", "run_agent_name": "lead_agent", "run_number": 4, "run_status": "success", "max_runs": null, "end_at": null,
  "schedule_type": "cron", "after_run_id": "…", "created_at": "2026-10-06T09:00:03+00:00" } ] }
```

`event` is `task_stopped` (the agent paused its own schedule, reason
`agent_stop`), `task_paused` (automatic pause, `consecutive_unmet`) or
`task_finished` (`max_runs`, `end_at`, or a one-time task's `once_done` /
`once_failed`); the vocabulary is pinned in
`contracts/scheduled_goal_notes_contract.json`. Each row is written in the
same transaction as the state change it reports and is unique per task,
transition and event, so recovery never adds a second one. `run_status` is the
last run's outcome (a stop or finish after a failed run says so);
`run_thread_id` is null when the occurrence never launched, and
`run_agent_name` is the agent that ran it (its run chat's route); `after_run_id` is
the newest run of the chat when the event was written (the chat shows the line
after that turn, else at the end). Rows keep a title snapshot and stay after
the task is deleted; deleting the chat removes them. Tasks created on the
Scheduled tasks page have no originating chat and no rows. IDs are for links
only.

**Create** returns `409 scheduler_not_running` (after the request validates)
while this Gateway process's scheduler is not running; the tasks page's
Duplicate is a create.

**Pause** of a `completed`, `failed` or `cancelled` task returns `409
task_finished`.

**Resume** accepts an optional renewal body:

```json
{ "max_runs": 70, "end_at": "2026-12-31T18:00:00" }
```

Each field is optional; `null` clears that cap (a chat-created task that runs
more often than hourly must keep one: `422 frequent_requires_limit`). The next
run is the stored one when still ahead, otherwise computed from now, so no
catch-up run happens; a one-time task whose time passed returns `422
once_time_passed`. Resuming an `enabled` task changes nothing. A task whose
safety cap is used up returns `409 limits_exhausted` unless the same request
renews the limit named in `params.limit`: for `max_runs`, a `max_runs` above
`params.used` or `null`; for `end_at`, a later `end_at` or `null`. A later
`end_at` alone does not renew a used-up `max_runs`.
A future `end_at` that falls before the next run returns `422
end_at_before_first_run` (also on a PATCH that changes the schedule).

**Trigger** (one trial run) returns:

```json
{ "id": "task-…", "triggered": true, "outcome": "launched", "existing": false, "thread_id": "…" }
```

`outcome` is `launched` or `queued`; `existing: true` means a run was already
waiting and no trial was added.

**Runs** rows add `run_number` (the automatic-run number counted like
`max_runs`; null for trials and runs that never launched), `total_tokens` of the
launched run (null if none), and `summary` (first line of the agent's final
reply as plain text; when that line ends with a colon, the list items that
follow it are appended, joined with `；` for CJK text and `; ` otherwise; at
most 160 characters).

**Errors (breaking change).** Every error these routes raise for a well-typed
request is coded:

```json
{ "detail": { "code": "limits_exhausted", "message": "All 5 automatic runs are used. Raise max_runs above 5 or clear it (max_runs: null) in the same request to reactivate.", "params": { "limit": "max_runs", "used": 5, "max_runs": 5, "end_at": null } } }
```

`message` stays English for API clients; `params` is omitted when empty.
Clients that read `detail` as a string must read `detail.message` instead.
Three errors keep their old shape: a `403` from route permissions is the plain
string `"Permission denied: <permission>"`, FastAPI's own `422` for malformed
JSON or wrong types (for example `"max_runs": "abc"`) keeps its list `detail`,
and the shared `503` `"Thread metadata store not available"` (a Gateway without
a thread store) stays a plain string. Codes the web UI translates: `invalid_request`, `invalid_schedule`, `invalid_schedule_type`, `invalid_timezone`, `interval_too_short`, `interval_too_long`, `once_in_past`, `once_too_soon`, `once_time_passed`, `invalid_context_mode`, `reuse_thread_requires_thread`, `thread_not_found`, `invalid_assistant`, `unknown_assistant`, `invalid_goal`, `goal_requires_fresh_thread`, `invalid_stop_condition`, `invalid_notification_group`, `invalid_max_runs`, `end_at_in_past`, `end_at_before_first_run`, `frequent_requires_limit`, `max_runs_not_above_used`, `limits_exhausted`, `task_not_found`, `task_running`, `run_queued`, `task_changed`, `task_finished`, `task_quota_exceeded`, `scheduler_not_running`, `scheduler_unavailable` (503: this Gateway has no scheduled-task persistence), `trigger_failed`. Codes only the chat capability
returns: `timezone_required`, `authentication_required`, `permission_denied`, `scheduler_tools_disabled`, `authority_expired`, `conversation_not_found`, `interactive_run_required`, `unsupported_action`, `unsupported_fields`, `task_id_required`, `note_not_verbatim`, `note_limit_reached`, `trial_requires_direct_request`, `no_stop_authority`, `occurrence_not_active`. The machine-readable list is
`contracts/scheduled_task_errors_contract.json`.

**Feature flag.** `GET /api/features` includes:

```json
{ "scheduled_tasks": { "available": true, "running": true, "tool_enabled": false, "min_interval_seconds": 60 } }
```

`available`: the task APIs have persistence. `running`: this process's
scheduler poller runs (tasks fire and can be created). `tool_enabled`: chats
can manage tasks and scheduled runs can stop their own schedule.
`min_interval_seconds`: shortest interval and earliest one-time delay.

**Browser timezone for chat-created tasks.** A run request may carry
`context.client_timezone` (an IANA name, at most 64 characters, for example
`"Asia/Shanghai"`). It is read only as the default timezone of tasks the
`schedule_task` tool creates in that turn; an unknown or malformed value is
ignored, and it never reaches the run config, the checkpoint or the prompt.

**Scheduled run messages.** A scheduled run's prompt message has the id
`scheduled-<task_run_id>` and carries `additional_kwargs.deerflow_scheduled_origin`
(`task_id`, `task_run_id`, `trigger`, `run_number`, `scheduled_for`, `timezone`,
`schedule_type`, `task_title`, `instructions`, `stop_condition`,
`standing_notes`), the user-written parts a client shows instead of the
launched text. Show an `interval` run's time in the viewer's zone (its stored
`timezone` may be the `"UTC"` placeholder of a task created without one) and
other runs in `timezone`. A new run conversation is titled
`"{task title} · MM-DD HH:MM"` in the task's zone, or `"{task title} · #{run}"`
when that zone is only the placeholder. The key is server-owned: it is
stripped from client-supplied messages and state updates.

**IM notices ("scheduled task updates").** With `channel_connections.enabled`,
each item of `GET /api/channels/providers` carries
`proactive_notifications` (bool): whether scheduled-task updates are pushed to
that app. WeCom, Feishu/Lark, WeChat, QQ private chat and opt-in DingTalk private
chat support proactive push. Settings shows which apps support it.
An occurrence queues at most one notice per target,
in the owner's `locale` preference (see Account Preferences), else
`channel_connections.notification_locale`. Notices carry no IDs and no links;
see `backend/docs/CONFIGURATION.md` for the events and the merge rule.

```json
{ "provider": "wecom", "display_name": "WeCom", "connection_status": "connected", "proactive_notifications": true }
```

**Runtime bot credentials.** `POST /api/channels/{provider}/runtime-config`
(body `{"values": {...}}`, keyed by the provider's `credential_fields`) and
`DELETE /api/channels/{provider}/runtime-config` are admin-only; they save or
disconnect the deployment's bot for that provider and answer with its provider
item. Password values come back masked (`********`); sending the mask back
keeps the stored value. A save whose channel fails to start on the serving
instance, or a disconnect whose channel fails to stop there, answers `400` and
stores nothing (under `channels.leader_lease` a non-holder stores the save and
the holder applies it on its next renewal tick). With a SQLite or
PostgreSQL database the values are stored encrypted with
`DEER_FLOW_CREDENTIALS_KEY` and shared by every Gateway instance; without a
usable key a save answers `503`. See `backend/docs/IM_CHANNEL_CONNECTIONS.md`.

---

## Error Responses

Most APIs return errors in this format (scheduled-task routes and skill export
return a coded object instead; see [Scheduled Tasks](#scheduled-tasks)):

```json
{
  "detail": "Error message describing what went wrong"
}
```

**HTTP Status Codes:**
- `400` - Bad Request: Invalid input
- `404` - Not Found: Resource not found
- `422` - Validation Error: Request validation failed
- `500` - Internal Server Error: Server-side error

---

## Authentication

DeerFlow supports four HTTP identity sources. They share the same thread/run isolation rules but differ in whether a row is created in `users` and how external identities are mapped. See [AUTH_DESIGN.md](AUTH_DESIGN.md) for the full design.

| Model | Entry | `users` table | Isolation key |
|---|---|---|---|
| Browser session | `access_token` cookie after login/register | Yes | `users.id` |
| OIDC / SSO | OAuth callback → cookie | Yes | `users.id` (see [SSO.md](SSO.md)) |
| IM channel binding | Connect code + `channel_connections` | Bound to registered user | `channel_connections.owner_user_id` |
| **Internal Auth** | `X-DeerFlow-Internal-Token` + `X-DeerFlow-Owner-User-Id` | **No** | Owner string on `threads_meta.user_id` |

**IM channel binding** and **Internal Auth** are both *platform-trust* integrations: DeerFlow trusts the channel/platform to authenticate end users. IM bindings persist the mapping in `channel_connections` / `channel_conversations` and require a DeerFlow `users` row. Internal Auth lets a platform call the Gateway API directly with a deployment-shared token and a per-request owner header—no `users` row, but thread/run/checkpoint isolation works the same way.

### Browser session (default)

DeerFlow enforces authentication for all non-public HTTP routes. Public routes are limited to health/docs metadata and these public auth endpoints:

- `POST /api/v1/auth/initialize` creates the first admin account when no admin exists.
- `POST /api/v1/auth/login/local` logs in with email/password and sets an HttpOnly `access_token` cookie.
- `POST /api/v1/auth/register` creates a regular `user` account and sets the session cookie.
- `POST /api/v1/auth/logout` clears the session cookie.
- `GET /api/v1/auth/setup-status` reports whether the first admin still needs to be created.

The authenticated auth endpoints are:

- `GET /api/v1/auth/me` returns the current user.
- `POST /api/v1/auth/change-password` changes password, optionally changes email during setup, increments `token_version`, and reissues the cookie. A `new_email` that another account already uses returns `400` `email_already_exists`, including an address registered while the request runs, and changes nothing.

Protected state-changing requests also require the CSRF double-submit token: send the `csrf_token` cookie value as the `X-CSRF-Token` header. Login/register/initialize/logout are bootstrap auth endpoints: they are exempt from the double-submit token but still reject hostile browser `Origin` headers.

User isolation is enforced from the authenticated user context:

- Thread metadata is scoped by `threads_meta.user_id`; search/read/write/delete APIs only expose the current user's threads.
- Thread files live under `{base_dir}/users/{user_id}/threads/{thread_id}/user-data/` and are exposed inside the sandbox as `/mnt/user-data/`.
- Memory and custom agents are stored under `{base_dir}/users/{user_id}/...`.

Note: MCP outbound connections can still use OAuth for configured HTTP/SSE MCP servers; that is separate from DeerFlow API authentication.

### Internal Auth (platform HTTP integration)

For server-to-server integrations (e.g. a Feishu or WeCom/Enterprise WeChat bot backend), configure:

```bash
export DEER_FLOW_INTERNAL_AUTH_TOKEN="<long-random-secret>"
```

| Header | Required | Description |
|---|---|---|
| `X-DeerFlow-Internal-Token` | Yes | Must match `DEER_FLOW_INTERNAL_AUTH_TOKEN`; missing/invalid → `401` |
| `X-DeerFlow-Owner-User-Id` | Yes for per-user isolation | Platform user id (e.g. `feishu_ou_alice`, `wecom_user_bob`); omit → `default` bucket |

Does **not** use browser cookies or CSRF tokens. Does **not** insert into `users`; sets `threads_meta.user_id` / `runs.user_id` from the owner header. DeerFlow validates only the platform token—not whether the owner id represents a real end user; user validity is entirely the platform's responsibility. See [AUTH_DESIGN.md — Internal Auth](AUTH_DESIGN.md#internal-auth-direct-http) for trust boundaries, persistence, and security notes.

Use the standard Gateway thread/run endpoints (`POST /api/threads`, `POST /api/threads/{thread_id}/runs/stream`, etc.) with the headers above on every request.

---

## Rate Limiting

No rate limiting is implemented by default. For production deployments, configure rate limiting in Nginx. `limit_req_zone` is valid only in the `http {}` block, `limit_req_status 429;` goes in the shared `server {}` block so every limited location inherits 429 (nginx's default status is 503), and `limit_req` goes in each `location {}` that proxies `/api/` and should share the limit. On the bundled shared listener, which also serves the frontend under `location /`, keep `limit_req` inside the API locations: put directly in `server {}`, it would also limit the frontend's static chunks and let them consume the API burst allowance. Put `limit_req` in `server {}` only when the listener serves API requests alone. The example's `/api/langgraph/` location also keeps the bundled configs' `rewrite ^/api/langgraph/(.*) /api/$1 break;` before `proxy_pass`: Gateway registers the native `/api/*` routes, so without that rewrite `POST /api/langgraph/runs/stream` would reach Gateway unchanged and return 404 instead of being served as `POST /api/runs/stream`, breaking the streaming examples later in this document.

```nginx
# http {}
limit_req_zone $binary_remote_addr zone=api:10m rate=30r/s;

# server {}
server {
    # Shared by every limited location below, so throttled requests answer 429
    # instead of nginx's default 503. Limit requests per API location, not
    # in server {}: the bundled server also serves the frontend under
    # location /, whose static chunks would consume the same burst.
    limit_req_status 429;

    # Longer-prefix and regex API locations match before /api/, so each one
    # that should share the limit needs its own limit_req line.
    location /api/langgraph/ {
        limit_req zone=api burst=60 nodelay;
        # Gateway registers the native /api/* routes, not /api/langgraph/*:
        # the bundled configs rewrite this prefix so POST /api/langgraph/runs/stream
        # reaches Gateway as POST /api/runs/stream. Keep this rewrite before
        # proxy_pass when copying the location.
        rewrite ^/api/langgraph/(.*) /api/$1 break;
        proxy_pass http://gateway;
    }

    location /api/models {
        limit_req zone=api burst=60 nodelay;
        proxy_pass http://gateway;
    }

    location ~ ^/api/threads {
        limit_req zone=api burst=60 nodelay;
        proxy_pass http://gateway;
    }

    # Catch-all for /api/* paths without a more specific location.
    location /api/ {
        limit_req zone=api burst=60 nodelay;
        proxy_pass http://gateway;
    }
}
```

The example uses the upstream name of the bundled local config (`docker/nginx/nginx.local.conf`); the Docker config proxies to `$gateway_upstream` and the Helm ConfigMap to `gateway_upstream`, so adjust `proxy_pass` when editing those files.

These values are sized for the web UI: opening a workspace sends a burst of parallel `/api/*` requests, and a tighter limit such as `rate=10r/s` with `burst=20` rejects part of that first load (nginx's default status `503`, or `429` with `limit_req_status 429`), so the UI renders only partially until a reload. An API-only deployment can use lower values; tune both to the expected burst.

The bundled configs also define separate API locations with longer prefixes or regexes, such as `/api/langgraph/`, `/api/models` and `~ ^/api/threads`, that match before `location /api/`. Add the same `limit_req` line to every API location that should share the limit. When adding it to an existing location, keep that location's other directives: in particular, keep the LangGraph `rewrite` before `proxy_pass` in `location /api/langgraph/`, or `POST /api/langgraph/runs/stream` will not reach the Gateway's `/api/runs/stream` route. Keep `limit_req_status 429;` in the shared `server {}` block: placed only inside `location /api/`, it would not apply to those sibling locations, which would keep answering throttled requests with nginx's default 503.

---

## Streaming Support

Gateway's LangGraph-compatible API streams run events with Server-Sent Events (SSE).

**Thread-scoped streaming** (thread must exist):

```http
POST /api/langgraph/threads/{thread_id}/runs/stream
Accept: text/event-stream
```

**Stateless streaming** (no pre-created thread; Gateway auto-creates one):

```http
POST /api/langgraph/runs/stream
Accept: text/event-stream
```

Both endpoints return `Content-Location: /api/threads/{thread_id}/runs/{run_id}`.
The DeerFlow web UI and LangGraph SDK clients rely on this header to discover the
assigned `thread_id` and `run_id` on the first message of a new chat.

Every SSE response (both create endpoints above, `GET /api/threads/{thread_id}/runs/{run_id}/join`
and `GET`/`POST /api/threads/{thread_id}/runs/{run_id}/stream`) carries the same headers:

```http
Content-Type: text/event-stream
Cache-Control: no-cache, no-transform
Connection: keep-alive
X-Accel-Buffering: no
```

`no-transform` keeps compressing proxies (for example the Next.js rewrite proxy
when the frontend runs with `pnpm start` and no nginx) from gzipping and therefore
buffering the stream; `X-Accel-Buffering: no` does the same for nginx. A reverse
proxy you put in front of the Gateway should not compress `text/event-stream`.

### SSE run errors

An `error` event from the run worker carries a JSON object with `message` and
`name`. If the error supplies a string `code`, the event also includes that code
and any of these fields that have the expected type.

| Field | When included |
|---|---|
| `retryable` | The error supplies a boolean indicating whether retrying may help. |
| `retry_after_seconds` | The error supplies a finite number of seconds to wait before retrying. Missing values, booleans, `NaN`, and infinities are omitted. |

Errors without a string `code` carry only `message` and `name`. Sandbox capacity
errors use `SANDBOX_CAPACITY_EXCEEDED`.

The JavaScript LangGraph SDK's `StreamError` exposes `message` and `name` from
the payload. To use the optional fields, read the JSON `data` from the raw SSE
`error` event.

### SSE replay retention and gaps

Clients may reconnect to a run stream with `Last-Event-ID`. Replay history is
bounded by `stream_bridge.queue_maxsize` (default `256`) and, for Redis, by the
rolling `stream_ttl_seconds`. A retained cursor resumes after that event with no
additional control frame.

The Memory bridge also remembers its exact last evicted event ID. Reconnecting
from that known predecessor replays every retained successor without a `gap`,
because none of the events after the cursor has been lost. This uses one ID per
run and does not increase the retained event count. Redis keeps its conservative
trimmed-cursor policy.

For other syntactically valid cursors older than the retained watermark, the
server sends exactly one `gap` event before any retained data and closes that
subscription without an `end` event:

```text
event: gap
data: {"code":"stream_replay_gap","run_id":"run-123","requested_event_id":"1718000000000-1","earliest_available_event_id":"1718000000100-42","latest_available_event_id":"1718000000200-84","recovery":"reload_durable_state"}

```

The frame deliberately has no SSE `id:`. Both `earliest_available_event_id` and
`latest_available_event_id` are `string | null` (they are `null` when no events
are retained in the buffer). Consumers must reload durable thread state and
persisted run events/messages, then may reconnect from `latest_available_event_id`
to follow newer live events, or rejoin without a cursor when the buffer is empty
(`latest_available_event_id` is `null`). A gap does not cancel the active run.
The same signal applies when a no-cursor subscriber has already established an
empty-stream wait but the first Redis wake-up falls behind before delivery; in
that case `requested_event_id` is `null`. Malformed cursor handling is
backend-specific and is not the same as a valid cursor that was evicted.

---

## SDK Usage

### Python (LangGraph SDK)

```python
from langgraph_sdk import get_client

client = get_client(url="http://localhost:2026/api/langgraph")
run_meta: dict[str, str] = {}


def on_run_created(meta) -> None:
    # langgraph-sdk 0.3.x parses Content-Location only when this callback is set.
    if meta.thread_id:
        run_meta["thread_id"] = meta.thread_id
    run_meta["run_id"] = meta.run_id


# Option A: stateless stream — no thread pre-creation
# Gateway auto-creates a thread and returns thread_id/run_id in Content-Location.
async for event in client.runs.stream(
    None,
    "lead_agent",
    input={"messages": [{"role": "user", "content": "Hello"}]},
    config={"configurable": {"model_name": "gpt-4"}},
    stream_mode=["values", "messages-tuple", "custom"],
    on_run_created=on_run_created,
):
    print(event)

thread_id = run_meta["thread_id"]  # persist before the next turn

# Option A (continued): same thread on the next turn
async for event in client.runs.stream(
    None,
    "lead_agent",
    input={"messages": [{"role": "user", "content": "What did I just ask?"}]},
    config={"configurable": {"thread_id": thread_id, "model_name": "gpt-4"}},
    stream_mode=["values", "messages-tuple", "custom"],
    on_run_created=on_run_created,
):
    print(event)

# Option B: thread-scoped stream — create thread first, then stream
thread = await client.threads.create()
async for event in client.runs.stream(
    thread["thread_id"],
    "lead_agent",
    input={"messages": [{"role": "user", "content": "Hello"}]},
    config={"configurable": {"model_name": "gpt-4"}},
    stream_mode=["values", "messages-tuple", "custom"],
    on_run_created=on_run_created,
):
    print(event)
```

### JavaScript/TypeScript

```typescript
// Using fetch for Gateway API
const response = await fetch('/api/models');
const data = await response.json();
console.log(data.models);

function parseRunLocation(contentLocation: string | null) {
  if (!contentLocation) return null;
  const match = /\/threads\/([^/]+)\/runs\/([^/]+)/.exec(contentLocation);
  if (!match) return null;
  return { threadId: match[1], runId: match[2] };
}

// Option A: stateless stream — no thread pre-creation
let threadId: string | undefined;
const firstResponse = await fetch("/api/langgraph/runs/stream", {
  method: "POST",
  headers: {
    "Content-Type": "application/json",
    Accept: "text/event-stream",
  },
  body: JSON.stringify({
    input: { messages: [{ role: "user", content: "Hello" }] },
    stream_mode: ["values", "messages-tuple", "custom"],
  }),
});

const created = parseRunLocation(firstResponse.headers.get("Content-Location"));
threadId = created?.threadId;
console.log("thread_id:", created?.threadId, "run_id:", created?.runId);

// Option B: continue the same thread on the next turn
const followUpResponse = await fetch("/api/langgraph/runs/stream", {
  method: "POST",
  headers: {
    "Content-Type": "application/json",
    Accept: "text/event-stream",
  },
  body: JSON.stringify({
    input: { messages: [{ role: "user", content: "What did I just ask?" }] },
    config: { configurable: { thread_id: threadId } },
    stream_mode: ["values", "messages-tuple", "custom"],
  }),
});

// Option C: thread-scoped stream when you already have a thread_id
const streamResponse = await fetch(`/api/langgraph/threads/${threadId}/runs/stream`, {
  method: "POST",
  headers: {
    "Content-Type": "application/json",
    Accept: "text/event-stream",
  },
  body: JSON.stringify({
    input: { messages: [{ role: "user", content: "Hello" }] },
    stream_mode: ["values", "messages-tuple", "custom"],
  }),
});

const reader = streamResponse.body?.getReader();
// Decode and parse SSE frames from reader in your client code.
```

### cURL Examples

```bash
# List models
curl http://localhost:2026/api/models

# Get MCP config
curl http://localhost:2026/api/mcp/config

# Upload file
curl -X POST http://localhost:2026/api/threads/abc123/uploads \
  -F "files=@document.pdf"

# Enable skill
curl -X PUT http://localhost:2026/api/skills/pdf-processing \
  -H "Content-Type: application/json" \
  -d '{"enabled": true}'

# Stateless stream — no thread pre-creation
curl -s -D - -N -X POST http://localhost:2026/api/langgraph/runs/stream \
  -H "Content-Type: application/json" \
  -H "Accept: text/event-stream" \
  -d '{
    "input": {"messages": [{"role": "user", "content": "Hello"}]},
    "config": {
      "configurable": {"model_name": "gpt-4"}
    },
    "stream_mode": ["values", "messages-tuple", "custom"]
  }'
# Read Content-Location: /api/threads/{thread_id}/runs/{run_id} from the headers.

# Continue the same thread on the next turn
curl -s -N -X POST http://localhost:2026/api/langgraph/runs/stream \
  -H "Content-Type: application/json" \
  -H "Accept: text/event-stream" \
  -d '{
    "input": {"messages": [{"role": "user", "content": "What did I just ask?"}]},
    "config": {
      "configurable": {"thread_id": "abc123", "model_name": "gpt-4"}
    },
    "stream_mode": ["values", "messages-tuple", "custom"]
  }'

# Thread-scoped flow — create a thread, then override the budget with 100 raw super-steps
curl -X POST http://localhost:2026/api/langgraph/threads \
  -H "Content-Type: application/json" \
  -d '{}'

curl -X POST http://localhost:2026/api/langgraph/threads/abc123/runs/stream \
  -H "Content-Type: application/json" \
  -H "Accept: text/event-stream" \
  -d '{
    "input": {"messages": [{"role": "user", "content": "Hello"}]},
    "config": {
      "recursion_limit": 100,
      "configurable": {"model_name": "gpt-4"}
    },
    "stream_mode": ["values", "messages-tuple", "custom"]
  }'
```

> Omit `config.recursion_limit` to use the Lead Agent's default budget of
> 50 turns. The last example overrides that budget for one run. See
> [Recursion Limit](#recursion-limit) for precedence and scheduled-task defaults.

## Workspace search

`POST /api/threads/search` additionally accepts an optional `query` (up to 256
characters). It matches a trimmed, case-insensitive literal substring of the
conversation title before pagination, preserving the existing array response.

`POST /api/search` requires `threads:read` and returns grouped title/message
matches for the current user. Message results additionally require `runs:read`
and an installed `workspace_search` extension provider.

```json
{"query":"报告","types":["thread","message"],"archived":null,"limit":20,"cursor":null}
```

`types` defaults to both kinds; `limit` is 1–100. `archived` is a nullable boolean;
`project_id` omitted includes every project, explicit null selects unassigned
threads. Blank queries return recent titles. The response is
`{items, cursor, indexing, messages_available}`. Each item carries `type`,
`thread_id`, `title`, `agent_name`, `archived`, `project_id`, `updated_at` and
`snippet` (plain-text `{text, matched?}` segments). Message hits also carry the
canonical `message_id`, thread-global `seq` and `role`. Preserve the query and
filters with each opaque cursor; invalid cursors return 400. When `indexing` is
true, retry the current page until historical backfill completes. Provider errors
return 503; without a provider, title search stays available.

`GET /api/threads/{thread_id}/messages/around?message_id=...&seq=...&limit=20`
requires `runs:read` and thread ownership. `seq` is an optional exact version hint;
`limit` (1–50) bounds each side of the target. The response contains `messages`,
`target_seq`, `has_before` and `has_after`. Hidden/superseded targets and stale
version hints return 404. Earlier/later navigation uses the boundary message as
the next anchor. The UI keeps these windows separate from live history.

## Chat archive and restore

`POST /api/threads/search` accepts `archived: true` for archived chats or
`archived: false` for recent chats (including legacy rows without an archive flag).
Omit the field or use null to include both. Filtering applies before `limit` and
`offset` and is scoped to the authenticated user. Combine it with the existing
`metadata` and `status` filters when needed.

Archive with `PATCH /api/threads/{thread_id}` and body
`{"metadata":{"deerflow_archived":true}}`; use false to restore. The flag must be
a JSON boolean. Writes containing only boolean pin/archive flags preserve
`updated_at` and all other metadata. The owner-checked endpoint returns the normal
thread metadata response; original thread and artifact URLs remain available.
Archiving does not cancel runs, pause schedules, or change retention.

### Proactive IM notification preferences

`GET/PATCH /api/channels/notification-preferences` is authenticated and owner-scoped.
Both require `X-Expected-User-Id` matching the authenticated viewer; a stale
account returns 409. Session mutations retain normal CSRF protection. The local
auth-disabled default identity is supported without creating an auth account.

With no overrides, GET and PATCH return `{ "feishu": true, "wecom": true, "wechat": true, "qq": true, "dingtalk": false }`.
PATCH accepts strict booleans or `null` for known provider and event fields.
Resetting DingTalk switches it off and cancels its pending notices. Other
providers reset to on. Ordinary tasks and goals also require the matching
event preference (`run_completed`, `run_failed` or `human_input_requested`),
which defaults to off. For DingTalk, `GET /api/channels/providers` reports
`private_notification_ready` separately from runtime connection status.
`private_notification_restricted` is `true` when a private chat is linked but
the robot's `allowed_users` excludes it.
Browser notification preferences and chat connection state remain independent.

Opt-out and cancellation of that owner's pending/sending outbox rows for the
provider commit together; the internal terminal reason is `disabled_by_owner`.
Retries consume no additional attempts, and opting back in cannot reopen the
old rows. The worker rechecks preferences and claim ownership before starting a
provider send. A provider call already started may still complete; it cannot be
retracted. All Gateway workers must be upgraded to honor the shared preference.
Migration `0041_im_notice_preferences` adds only a small owner/provider preference
table; downgrade removes these choices, so subsequent upgrades use defaults.
