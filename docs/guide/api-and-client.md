# API Access and Python Client

## Existing-Run Stream Actions

Existing-run SSE joins are observation-only on `GET`: supplying
`action=interrupt|rollback` returns `405`. Cancellation on this stream route is
`POST`-only and requires the `runs:cancel` permission. Accordingly, the OpenAPI
contract exposes `action` and `wait` only on `POST`; the `GET` operation exposes
only its path parameters.

## Personal Access Tokens

Non-interactive clients (CI pipelines, scripts, server-to-server integrations)
can call the Gateway API with a **personal access token (PAT)** instead of a
browser session. Create one while logged in via `POST /api/v1/auth/pats` — the
raw `dfp_...` value is shown exactly once; only its SHA-256 digest is stored —
then send it as a Bearer credential:

```http
POST /api/threads/search
Authorization: Bearer dfp_...
Content-Type: application/json

{}
```

Each token uses its owner's identity, and its scopes can narrow the owner's
permissions. The Gateway admits PATs only to allowlisted routes, including
thread, run, and project operations. A valid PAT can call
`GET /api/v1/auth/me` to confirm its identity. PATs require SQLite or
PostgreSQL. Revocation takes effect on the next request.
[PAT API reference](../../backend/docs/API.md#personal-access-tokens)

A CI pipeline can deploy agents, schedules, and managed subagents with their
respective scopes. Set `agents_api.enabled` to `true` in `config.yaml` to use
the agent management API. The PAT exception for admin operations applies only to
managed-subagent writes and requires `subagents:write` from an admin token owner.
[Deployment routes and required scopes](../../backend/docs/API.md#agent-configuration-by-pat)

## Embedded Python Client

For a named agent, `DeerFlowClient` uses the saved `model` before the global
default. An explicit constructor or per-call `model_name` takes precedence.
An empty or removed saved model falls back to the global default, matching the Gateway.
The agent's `model_settings` sampling overrides apply to the selected model,
as they do through the Gateway. Call `client.reset_agent()` after editing the
saved model configuration.
The saved `reasoning_effort` is also honored. Pass `reasoning_effort="low"`,
`"medium"`, or `"high"` to `chat()` or `stream()` to override it for one call;
an explicit `None` uses the model profile's default effort instead. Concurrent
calls on different threads keep their own effective reasoning effort.
The [`write_file` budget hint](sandbox.md#sandbox--file-system) reflects the
effective model's output token limit after agent and thinking-mode overrides.

User messages are framed as untrusted input. Reserved XML-like tags are escaped
for model context only when present; tag-free URLs and shell commands retain
their ampersands unchanged. Encoded payloads include a note to decode exactly
once when reproducing the original text in files, code, or tool-call arguments. This preserves XML
angle brackets and literal HTML entities in verbatim-content requests while
keeping user-supplied tags separate from framework instructions. Copied encoding
notes are treated as user text; only request-local program state permits reuse
of an already encoded frame.

`chat()` and `stream()` preserve text appended by model middleware before the
first state snapshot, emitting only the suffix after the streamed text.

For `DeerFlowClient(agent_name="researcher")`, the named agent's `mcp_plugins`
selection applies to both the lead agent and its `task` / `batch_task`
delegations: `null` inherits all enabled MCP plugins, `[]` selects none, and
installation IDs select only those plugins. Call `client.reset_agent()` after
editing the saved agent configuration to refresh the selection.

The named agent's `tool_groups` also selects configured and extension tools for
the embedded lead agent and its delegations. `null` inherits all groups, `[]`
selects no groups, and a list selects those groups. Built-in tools and MCP plugin
selection retain their own policies. Call `client.reset_agent()` after changing
the saved group selection.

`DeerFlowClient.stream()` includes `summary_text` in each `values` event. This is the current compacted context summary, or `None` when absent. Consumers can record changes without reading checkpoint internals; repeated snapshots may carry the same summary, and an initial snapshot may already contain one from an earlier turn.

DeerFlow can be used as an embedded Python library without running the full HTTP services. The `DeerFlowClient` provides direct in-process access to all agent and Gateway capabilities, returning the same response schemas as the HTTP Gateway API.

The HTTP Gateway exposes `DELETE /api/threads/{thread_id}` to remove a thread's
files, checkpoints, and metadata. If checkpoint deletion fails, the Gateway
returns 500 and retains the owner record for retry.
[Thread cleanup API](../../backend/docs/API.md#thread-cleanup)

Thread IDs are case-sensitive on every volume. Lowercase IDs keep their directory
names. A directory for an ID containing uppercase letters starts with `~`
followed by the lowercase hexadecimal encoding of the original ASCII ID.
Clients continue using the original ID in API and artifact URLs.
Local tools resumed from an older checkpoint use the migrated workspace,
uploads and outputs directories for the running thread. A pending
`present_files` call can still present an absolute path saved under that
thread's original outputs directory.

When upgrading an existing installation, stop the old Gateway workers and
sandboxes before starting the new version. At first startup the Gateway uses
thread metadata to migrate existing directories. Every recorded case variant
must have its own matching directory. A backup from a case-insensitive volume
can contain a single mixed directory even after restoration on Linux.
The Gateway preserves groups with missing spellings or uncertain ownership in
`threads/.case-conflicts/` on the same mount and logs its location. Earlier
recovery copies remain in the sibling `threads.case-conflicts/` directory.
The user-isolation migration applies the same check before distributing global
directories to owners. Its `--dry-run` report shows which directories it will
preserve. User IDs that differ only in case are matched to their actual
filesystem directories. During user isolation, JSONL run history stays in the
global thread's `runs/` directory, including its sequence watermark. The
script moves the remaining thread data to the owner. Each session can then
receive new files independently. Restore old files to their respective sessions
after verifying ownership. Restart sandboxes with fresh mounts after the upgrade.

When JSONL events use a working-directory `.deer-flow` separate from
`DEER_FLOW_HOME`, the Gateway migrates only the global
`threads/<directory>/runs/` histories there. Ambiguous histories go to
`threads/.case-conflicts/jsonl~<directory>/runs/`, leaving a separate recovery
location for a later attachment migration. The event-only upgrade writes
`.jsonl-directory-layout-v4`; a full data-home upgrade uses its own marker.
If this directory later becomes the data home, the Gateway reunites the old
attachments with the migrated history when the database identifies a single
matching thread. The offline user-isolation migration recognizes the same
layout and leaves the history in the global bucket. If both directories hold
run history, the migration preserves the old directory for manual recovery.

If an earlier user-isolation migration already moved `runs/`, stop writers and
verify which thread owns the event files. When the matching global `runs/`
path is absent, restore that entire directory, including `.seq-watermark`.
If both locations contain history, keep both copies for reconciliation.

With an in-memory database, the Gateway has no historical inventory and
preserves raw thread directories in the recovery folder. To migrate known
sessions directly, supply their original IDs and owners to the offline
upgrade below before starting the Gateway. If the upgrade reports a symbolic
link or Windows junction in the storage layout, it leaves the upgrade pending.
With writers stopped, expose the reported backing directory at that location
as a regular directory or filesystem mount, then retry. Completed moves are
safe to retry.

The Gateway rechecks roots marked `.thread-directory-layout-v2` or
`.thread-directory-layout-v3`. These versions could assign an entire mixed
directory to one session or owner. Because the previous assignment has no
record of its source files, existing directories for recorded case collisions
are preserved for manual review. Recovery copies from this pass have a
`v2~` or `v3~` prefix. The completed upgrade writes `.thread-directory-layout-v4`.

From `frontend/`, `pnpm demo:save <thread-url>` writes the encoded directory
under `public/demo/threads/`. It uses the current Gateway user's ID to find local
uploads and outputs in the Gateway's data volume. Local `make dev` uses
`backend/.deer-flow`. If a standalone thread store also exists under the
project root, set `DEER_FLOW_HOME` to select the running Gateway's data.
For a custom mount, point it to the upgraded data home containing
`.thread-directory-layout-v4`. If a previous
export contains uploads or outputs and the source `user-data/` directory is
unavailable, the exporter keeps the previous package. Restore the mount and
run the same command again. Keep original thread IDs in the showcase catalog
and artifact allowlist.

For a standalone embedded client or a separately mounted provisioner data
volume, run `deerflow.persistence.thread_meta.directory_upgrade.upgrade_thread_root(root, rows)`
before resuming file access. Pass the data root containing `threads/` or
`users/` and the inventory of original `(thread_id, user_id)` pairs. Include
both spellings of any known historical collision.

An embedded `DeerFlowClient(config_path="custom/config.yaml")` keeps the process
config singleton on that file, even after a working-directory change. Later edits
to the file are still detected. Call `reload_app_config()` without a path to resume
ambient config discovery, or `reset_app_config()` to clear the cached selection.

For database-backed run events, deleting a run preserves its thread's sequence watermark. Thread deletion removes that watermark once no events remain, allowing a recreated thread to restart at sequence 1. Owner-scoped deletion preserves the watermark when another owner's events remain.

Single-process JSONL event storage also retains the thread sequence watermark
across run deletion and restarts, so clients using `after_seq` do not miss later
messages. Keep `runs/.seq-watermark` with the run files when backing up this
backend. New or replaced watermarks inherit the deleted run file's permission bits.
Deleting the complete thread removes the watermark and resets allocation.

Thread IDs may be supplied by callers and do not have to be UUIDs. Explicit
IDs must contain 1–64 ASCII letters, digits, hyphens, or underscores
(`^[A-Za-z0-9_-]{1,64}$`). DeerFlow generates a UUID only when `thread_id` is
omitted or `None`; an explicitly supplied empty string is invalid.
Concurrent `POST /api/threads` requests and automatic run metadata creation share
same-ID admission in one Gateway, preserving the first thread's metadata and status.
HTTP retries also preserve its current checkpoint. SQL-backed Gateways retain
duplicate-insert recovery across workers.
Existing route-addressable threads created under older, looser rules remain
readable and deletable, but cannot start new runs or create new filesystem or
sandbox state. Legacy deletion skips local path cleanup when the ID is not
safe under the canonical contract. For canonical legacy threads whose
conversation exists only in LangGraph checkpoints, DeerFlow seeds an empty
run-event feed from the checkpoint before the first new run so
`/messages/page` keeps both the old and new turns.

```python
from deerflow.client import DeerFlowClient

client = DeerFlowClient()

# Chat
response = client.chat("Analyze this paper for me", thread_id="my-thread")

# Streaming (LangGraph SSE protocol: values, messages-tuple, end)
for event in client.stream("hello"):
    if event.type == "messages-tuple" and event.data.get("type") == "ai":
        print(event.data["content"])
    elif event.type == "messages-tuple" and event.data.get("type") == "tool" and "artifact" in event.data:
        # Structured tool artifacts (for example, ask_clarification cards)
        # are preserved when the ToolMessage provides one.
        print(event.data["artifact"])

# Configuration & management — returns Gateway-aligned dicts
models = client.list_models()        # {"models": [...]}
skills = client.list_skills()        # {"skills": [...]}
client.update_skill("web-search", enabled=True)
client.upload_files("thread-1", ["./report.pdf"])  # {"success": True, "files": [...]}
client.set_goal("thread-1", "finish the implementation and make all tests pass")
client.get_goal("thread-1")       # {"goal": {...}} or {"goal": None}
client.clear_goal("thread-1")
```

When continuing a thread, `values` still contains the full conversation state, while `messages-tuple` and `end.usage` cover only the current turn.

The embedded client's `end.usage` sums usage deltas across streamed chunks,
including providers such as native Gemini that report usage more than once per
reply. The completed message's usage is reconciled without counting those
chunks again; a lower completed-message count does not subtract tokens already
reported by chunks. Signed provider corrections in chunks remain supported, as
do providers that report usage only at completion.

Concurrent `upload_files()` calls preserve filenames absent at the start of each
call by assigning numeric suffixes and returning the actual saved names. The same
rule applies to new Markdown companions. Exact names already present retain
replacement behavior. Convertible files use one private source capture through
all filename retries and conversion, preserving the original permissions and
timestamps. Detected staging-file substitution is rejected; staging cleanup
failures are logged without masking the upload outcome.

The HTTP Gateway accepts `values`, `messages-tuple`, `updates`, `debug`, `tasks`, `checkpoints`, and `custom` stream modes. Unsupported modes such as `messages` and `events`, unsupported non-default run options such as webhooks, delayed execution, or `multitask_strategy="enqueue"`, and undeclared SDK options such as checkpoint durability overrides return `422` before execution instead of being silently ignored or downgraded.

All dict-returning methods are validated against Gateway Pydantic response models in CI (`TestGatewayConformance`), ensuring the embedded client stays in sync with the HTTP API schemas. See `backend/packages/harness/deerflow/client.py` for full API documentation.
