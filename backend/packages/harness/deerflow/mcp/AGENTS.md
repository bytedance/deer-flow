# MCP (`deerflow/mcp/`)

This package exposes MCP tools to agents through `langchain-mcp-adapters`. It
manages OAuth, per-user credentials and server configs, pooled stdio sessions
and durable tasks in `mcp/tasks/`. See the [operator guide](../../../../docs/MCP_SERVER.md)
and [task control leases](../../../../docs/mcp-control-leases.md).

## Verify

```bash
cd backend
python -m pytest tests -q -k "mcp"
make test-blocking-io
```

## Sessions and cache

- Key stdio sessions by server, scope, event loop and domain (`deployment` or
  `personal`) to isolate same-named servers. Each sync call creates a loop,
  so parallel calls use separate subprocesses.
- Drain session owners before `loop.close()` so teardown runs. `asyncio.run()`
  drains them automatically.
- On thread deletion, use `close_thread_scope` to close every incarnation of the
  user/thread pair. Reserve `close_scope` for one exact scope key.
- Compare the resolved config path and content signature. Coarse timestamps
  can hide changes across workers.
- In `get_cached_mcp_tools()`, fall back to `asyncio.run()` only for a missing
  or closed loop. Retrying discovery on error can respawn every stdio server.
- The submitter installed at startup controls task tool availability. Restart
  after changing `mcp_tasks`.
- On disconnect, wait at most `SESSION_CLOSE_TIMEOUT` for cleanup and return
  the original transport error. Keep strong references to unfinished teardown
  tasks in `_teardown_tasks`.

## Credentials

- **Header names are case-insensitive.** Every credential interceptor writes
  through `apply_header_overrides`. A second key that differs only in case would
  send two `Authorization` headers.
- **Read the run context from `request.runtime`** in an interceptor. Context
  variables are not reliable there, because the adapter may call from another
  task.
- **Credential sources** include deployment OAuth, agent grants, per-user
  `user_auth`, and per-request `headers_from_context`. A missing
  credential fails the call. It never falls back to another user's or to the
  deployment credential.
- **The OAuth store keeps refresh tokens only**, encrypted and keyed by scope,
  owner and server. Personal managers pass `owner_user_id`.
- **Background task calls have no request.** `McpTaskToolCaller` binds the task
  owner's identity for the call and restores the previous value afterwards.
- **Agent grants are live policy, not run snapshots.** Every protected call
  rechecks the operator binding, and for `grants: runtime` the stored grant
  (in force only while its recorded agent, server, destination and OAuth client match),
  even with a cached token. An unreadable grant store denies the call. Durable references
  retain the admitted definition revision; definition rollouts preserve them,
  while grant revocation denies them. See the per-agent section in the MCP guide.

## Results

- **Never put base64 payloads in text.** Unsupported content (inline audio) raises
  a recoverable tool error, and the stdio conversion reports an error result with
  no text block by content shape, never the payload. sse/http tools keep
  `langchain-mcp-adapters`' conversion, which still stringifies that fallback;
  `ToolErrorHandlingMiddleware` redacts inline `base64` fields and `data:`
  payloads from tool error messages before truncation, so neither the
  model-visible message nor the checkpoint carries the bytes.
- **`ResourceLink` items do not become URL-sourced `file` blocks.** Chat
  Completions serialization rejects them, and a checkpointed block would break
  every later turn of the thread.
- **Stdio file paths.** A local path that a stdio server returns is translated to
  `/mnt/user-data/...` only when the file exists inside the thread's user-data
  tree. Files outside it are never copied or rewritten.
- **Routing hints** are resolved in `get_mcp_tools()`, where the server name and
  the original tool name are both known, and stored in tool metadata. Prompt
  rendering reads that metadata. Do not add a second routing mechanism.

## Durable tasks

- A long-running MCP task is a database row, not agent-loop state. The Agent
  submits and returns. A worker polls, cancels and delivers the notification.
- Poll and cancel are claimed under a control lease. A snapshot write that the
  ownership fence rejects is logged and dropped, because a peer worker owns the
  task. Do not retry it.
- Notification delivery failures use their own counter and backoff. They are
  separate from the dispatch attempt that forms the idempotency key.
- Payloads stored on the row are bounded. An oversized or invalid payload becomes a
  permanent task failure and is not truncated.

## Trust

- **The HTTP API is untrusted input even from an admin session.** Stdio launch
  commands that arrive through the API are screened (launcher options, exec flags,
  environment names). This is defense in depth. The boundary is admin
  authentication, because `npx` and `uvx` run remote packages by design.
- **Personal configs** live under the user's root, hold literal values and never
  enter the deployment tool cache. Owner and current revision are checked before
  every call.
- **Personal servers on private networks** need current administrator authority at
  discovery and on every call. Look the role up each time; do not capture it.
- **Public-network personal clients** keep `trust_env=False`, DNS screening and
  per-origin connection pools. TLS trust loads in a worker thread.
