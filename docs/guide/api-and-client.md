# API Access and Python Client

## Existing-Run Stream Actions

Existing-run SSE joins are observation-only on `GET`: supplying
`action=interrupt|rollback` returns `405`. Cancellation on this stream route is
`POST`-only and requires the `runs:cancel` permission. Accordingly, the OpenAPI
contract exposes `action` and `wait` only on `POST`; the `GET` operation exposes
only its path parameters.

## Cancel Actions on a Cancelled Run

Cancel idempotency is scoped to what the request asks for. An
`action=interrupt` request on any already-cancelled run stays a no-op success
— including a run whose accepted cancellation was a rollback. A rollback
retry while that rollback is still finalizing also keeps its acceptance, but
only while the owning worker can still finish it: once that worker's lease
has lapsed, a cancelled run is never reclaimed, so the retry returns `409`
rather than reporting an acceptance nobody can execute. When the serving
worker can read the durable row and confirm that lease has lapsed, that
`409` says the accepted rollback's executor is no longer alive; a run
cancelled without a recorded rollback keeps the distinct "without an
accepted rollback" detail. A
`action=rollback` request on a run cancelled without an accepted rollback is
a different request, not a retry: the pre-run rollback point no longer
exists, so both `POST /cancel` and the `POST` stream join return `409`
instead of silently accepting a rollback that would never run.

The success response form depends on whether the serving worker can observe
the run. On the worker that owns the run, `POST /cancel` returns `202`, or
`204` with `wait=true` once the worker task has stopped, and the `POST`
stream join streams the shutdown as SSE. When the request lands on another
worker and its stream bridge cannot observe the owner's stream, both
endpoints return an empty `202` instead: the cancellation is accepted, but
that worker can neither stream the shutdown nor confirm completion, so
`wait=true` does not block. Read the run record or the thread state to
observe the outcome in that case.

You can manually restore selected writable fields if you know their pre-run
values. `POST /api/threads/{thread_id}/state` applies the supplied `values`
in a new checkpoint. Use `POST /api/threads/{thread_id}/history` for the fields
it exposes. Older history entries include only limited state, such as the title.
A manual update to the current head is a partial recovery. Omitted state,
such as artifact references or extension channels, can still reflect the
run. The update leaves sandbox files as they are. On delta threads, target
the current head as described in
[resume and rollback](../../frontend/src/content/en/harness/checkpoints/resume-and-rollback.mdx).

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

User workspaces, legacy global workspaces, JSONL event histories and static demo exports distinguish thread ID casing on every filesystem.
Lowercase IDs keep their directory name. IDs containing uppercase letters use
`~` followed by the hex-encoded ID. Clients use the original ID in requests and links.

Stop Gateway workers and sandboxes before upgrading. On startup with a persistent database, the Gateway moves
directories whose spelling and owner match the thread records. It logs and preserves
unmatched or shared files under `.attachment-recovery/` in the affected thread bucket for
manual recovery. The check uses the source filesystem’s case behavior, so perform
the upgrade before transferring old data to a volume with different case behavior.
Restart sandboxes after migration to refresh their mounts.

For standalone or embedded storage, stop all writers and run the volume upgrade
before opening existing data with the new code. Use the following helpers from
`deerflow.persistence.thread_meta.directory_upgrade` with the historical thread
inventory. A memory-backed Gateway initializes fresh volumes automatically. If
it finds old thread files without an upgrade marker, it requires this offline
step because it has no durable inventory.

| Existing volume | Upgrade call |
| --- | --- |
| User workspaces | `upgrade_user_thread_root(data_root, rows)` with the original `(thread_id, owner)` pairs |
| Global workspaces and JSONL in the same root | `upgrade_global_thread_root(data_root, thread_ids)` |
| Separate JSONL root | `upgrade_global_thread_root(event_root, thread_ids, runs_only=True)` where `event_root` contains `threads/` |
| Provisioner hostPath | `upgrade_thread_bucket(host_path, thread_ids, user_data_only=True)` where `host_path` contains the individual thread directories |

Pass roots as Python `Path` objects. The default JSONL root is `.deer-flow` under
the Gateway working directory, even when `DEER_FLOW_HOME` points elsewhere.
If the original inventory is lost, an empty
inventory preserves unattributed directories for manual recovery. When the
provisioner hostPath doubles as the global thread bucket, finish its upgrade
first. The global upgrade leaves its attachment mounts intact. The user-isolation
importer leaves JSONL files and their sequence watermark together under
`threads/<directory>/runs/`. Re-export custom mixed-case static demos from
verified history and attachments before serving the updated site. Bundled
lowercase demo URLs stay the same.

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

`upload_files()` checks names against existing uploads and the current batch
without regard to case, including generated Markdown companions. If `Report.txt`
already exists, uploading `report.txt` saves it as `report_1.txt` and returns
that name in `filename`. If a concurrent upload takes the same name, the client
retries with a numeric suffix. Convertible files use one private source capture
through all filename retries and conversion, preserving the original permissions and
timestamps. Detected staging-file substitution is rejected; staging cleanup
failures are logged without masking the upload outcome.

The HTTP Gateway accepts `values`, `messages-tuple`, `updates`, `debug`, `tasks`, `checkpoints`, and `custom` stream modes. Unsupported modes such as `messages` and `events`, unsupported non-default run options such as webhooks, delayed execution, or `multitask_strategy="enqueue"`, and undeclared SDK options such as checkpoint durability overrides return `422` before execution instead of being silently ignored or downgraded.

All dict-returning methods are validated against Gateway Pydantic response models in CI (`TestGatewayConformance`), ensuring the embedded client stays in sync with the HTTP API schemas. See `backend/packages/harness/deerflow/client.py` for full API documentation.
