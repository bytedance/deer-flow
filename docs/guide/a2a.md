# Agent2Agent (A2A) Protocol

DeerFlow's Gateway speaks the [Agent2Agent (A2A) protocol](https://a2a-protocol.org/)
so other agents can discover it, send messages, stream responses, inspect tasks,
and cancel work without speaking DeerFlow's native API.

A2A is a projection over the existing Gateway run lifecycle:

| A2A concept | DeerFlow resource |
| --- | --- |
| `contextId` | Thread id (`thread_id`); reused conversations keep history |
| `taskId` | Run id (`run_id`) |
| `message/send` | Create a run and wait for it to finish |
| `message/stream` | Create a run and stream assistant text as A2A SSE events |
| `tasks/get` | Read run state and the final assistant text |
| `tasks/cancel` | Interrupt the active run |
| `tasks/resubscribe` | Join a running task's event stream |

Run admission, owner isolation, model permissions, sandboxing, skills, memory,
and cancellation all go through the same Gateway checks as the native API.

## Endpoints

| Endpoint | Purpose |
| --- | --- |
| `GET /.well-known/agent-card.json` | Public Agent Card (also served at `/api/a2a/.well-known/agent-card.json`) |
| `POST /api/a2a` | JSON-RPC 2.0 endpoint |

The nginx configs in `docker/nginx/` and the Helm chart proxy the well-known
Agent Card path to the Gateway. The JSON-RPC endpoint is under `/api/`, so the
existing `/api/` proxy rule already forwards it.

The Agent Card advertises protocol version `0.3.0` and JSON-RPC transport. Both
the current method names (`SendMessage`, `SendStreamingMessage`, `GetTask`,
`CancelTask`, `SubscribeToTask`) and the 0.2 slash-style aliases
(`message/send`, `message/stream`, `tasks/get`, `tasks/cancel`,
`tasks/resubscribe`) are accepted.

```bash
curl http://localhost:2026/.well-known/agent-card.json
```

The card's `url` is derived from the request base URL. When the Gateway runs
behind a reverse proxy that rewrites the public scheme or host, ensure the proxy
forwards `Host` and `X-Forwarded-Proto` so the advertised URL matches the
caller-visible address.

## Authentication

The Agent Card is public and only advertises the built-in agent skill. Per-user
custom agents are not listed on the card.

`POST /api/a2a` uses normal Gateway authentication. Non-interactive A2A clients
should create a [personal access token](api-and-client.md#personal-access-tokens)
and send it as a Bearer credential:

```http
POST /api/a2a
Authorization: Bearer dfp_...
Content-Type: application/json
```

Each JSON-RPC method requires the matching route permission, and a PAT scope must
grant it too:

| Method | Permission |
| --- | --- |
| `SendMessage`, `SendStreamingMessage` | `runs:create` |
| `GetTask`, `SubscribeToTask` | `runs:read` |
| `CancelTask` | `runs:cancel` |

Thread ownership is checked against the authenticated user before a task is
returned or cancelled. A task on another user's thread is reported as
`-32001` Task not found, without revealing that it exists. If you call the
endpoint with a browser session cookie instead of a Bearer token, include the
CSRF token as with other Gateway `POST` routes.

## Sending messages

A message must contain one or more `text` parts. `contextId` selects the thread
to run on; omit it to start a new thread (the response task's `contextId` carries
the generated thread id). The generated thread id is derived from the owner and
`messageId`, so retrying a first message before the client knows its context
still lands on the same thread. `messageId` is required and is used as a run
idempotency key scoped to the owner and thread, so retrying the same message does
not start a second run.

Set `assistant_id` in `params.metadata` or `message.metadata` to target a custom
agent; otherwise the default lead agent runs.

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "message/send",
  "params": {
    "message": {
      "kind": "message",
      "messageId": "msg-001",
      "role": "user",
      "contextId": "my-thread",
      "parts": [{ "kind": "text", "text": "Summarize the server logs." }]
    }
  }
}
```

`message/send` blocks until the run completes and returns a `Task`. Pass
`"configuration": {"blocking": false}` to return the current task snapshot as
soon as the run is admitted, then poll `tasks/get` (or cancel with
`tasks/cancel`) while the agent works:

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "result": {
    "kind": "task",
    "id": "6f0c5c2e-8d0b-4a7e-9b7f-0f7e2b3c9a11",
    "contextId": "my-thread",
    "status": { "state": "completed", "timestamp": "2026-12-20T10:00:05+00:00" },
    "artifacts": [
      {
        "artifactId": "6f0c5c2e-8d0b-4a7e-9b7f-0f7e2b3c9a11-response",
        "name": "response",
        "parts": [{ "kind": "text", "text": "The logs show ..." }]
      }
    ],
    "history": [
      {
        "kind": "message",
        "messageId": "msg-001",
        "role": "user",
        "parts": [{ "kind": "text", "text": "Summarize the server logs." }],
        "contextId": "my-thread"
      }
    ],
    "metadata": {
      "deerflow": {
        "threadId": "my-thread",
        "runId": "6f0c5c2e-8d0b-4a7e-9b7f-0f7e2b3c9a11",
        "assistantId": "lead_agent"
      }
    }
  }
}
```

Use the returned `id` as the `taskId` for later `tasks/get`, `tasks/cancel`, or
`tasks/resubscribe` calls.

## Streaming

`message/stream` (or `SendStreamingMessage`) returns `text/event-stream`. Each
SSE `data:` line is a JSON-RPC response whose `result` is an A2A event:

1. A `Task` event for the newly created run.
2. A `status-update` event with state `working` and `final: false`.
3. Zero or more `artifact-update` events carrying assistant text deltas. The
   first chunk has `append: false`; later chunks have `append: true`. Leading
   reasoning tags are withheld, including tags split across chunks, so
   reasoning never reaches the client.
4. On success, a final replacement `artifact-update` (`append: false`,
   `lastChunk: true`) when the durable final answer differs from the text
   streamed so far, then a final `status-update` event with `final: true` and
   the terminal state.

```bash
curl -N http://localhost:2026/api/a2a \
  -H "Authorization: Bearer $DEERFLOW_PAT" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": 2,
    "method": "message/stream",
    "params": {
      "message": {
        "role": "user",
        "messageId": "msg-002",
        "parts": [{ "kind": "text", "text": "Write a short poem." }]
      }
    }
  }'
```

If the task is already terminal when the stream starts, the response is a single
`Task` event. If a stream falls behind the Gateway's retained event buffer, it
ends without a final event; call `tasks/get` for the durable task state. When a
worker dies before publishing the stream end marker, or the run finishes and its
stream is cleaned up before this subscriber reads anything, the stream refreshes
the run and emits the final status. A client disconnect does not cancel the run
(`on_disconnect` is `continue`); cancel explicitly with `tasks/cancel`.

`tasks/resubscribe` joins an existing task's stream using the same event shapes.

## Reading and cancelling tasks

```json
{ "jsonrpc": "2.0", "id": 3, "method": "tasks/get", "params": { "id": "<taskId>", "historyLength": 10 } }
```

```json
{ "jsonrpc": "2.0", "id": 4, "method": "tasks/cancel", "params": { "id": "<taskId>" } }
```

`tasks/cancel` interrupts the run and returns the updated `Task`. Cancelling a
task that is already completed or failed returns `-32002` Task not cancelable;
cancelling an already-cancelled task returns the canceled task. `historyLength:
0` omits the task history.

`tasks/get` on an active task returns its current status snapshot (`submitted`
or `working`) without reading final text. Poll again to observe completion; the
response that first reports `completed` carries the complete final answer. The
task history repeats the complete original user message from the admitted run
input.

Run states map to A2A task states as follows:

| DeerFlow run status | A2A task state |
| --- | --- |
| `pending` | `submitted` |
| `running` | `working` |
| `waiting_for_input` | `input-required` (with the pending question in `status.message`) |
| `success` | `completed` (final assistant text in the `response` artifact) |
| `interrupted` | `canceled` |
| `error`, `timeout` | `failed` (error text in `status.message`) |

## Supported scope and limitations

- Text input only (`text/plain`). `file` and `data` parts return `-32005`
  Content type not supported.
- Push notifications are not supported; a `pushNotificationConfig` returns
  `-32003`.
- Continuing an existing task by sending `message.taskId` is not supported
  (`-32004`). Send the follow-up with the same `contextId` to keep the thread's
  conversation history; it starts a new task/run.
- The response artifact contains the final assistant text, not generated files
  or workspace artifacts. Use the native thread APIs to download files. Leading
  `<think>` reasoning blocks and structured reasoning content blocks (such as
  `{"type": "reasoning", "text": ...}`) are excluded; only visible text blocks
  are returned, while literal tags inside the answer stay intact.
- `tasks/get` and `message/send` keep returning the complete final answer from
  durable run messages after the run record is evicted from memory.
- A run waiting for input is reported as `input-required`; answer it through the
  native thread/run input flow and continue the thread.
- Error responses use standard JSON-RPC codes (`-32700`, `-32600`, `-32601`,
  `-32602`, `-32603`) plus A2A codes `-32001` Task not found, `-32002` Task not
  cancelable, `-32003` Push notifications not supported, `-32004` Unsupported
  operation, and `-32005` Content type not supported.
