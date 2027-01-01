# MCP (Model Context Protocol) Configuration

DeerFlow supports configurable MCP servers and skills to extend its capabilities, which are loaded from a dedicated `extensions_config.json` file in the project root directory.

## Setup

1. Copy `extensions_config.example.json` to `extensions_config.json` in the project root directory.
   ```bash
   # Copy example configuration
   cp extensions_config.example.json extensions_config.json
   ```
   
2. Enable the desired MCP servers or skills by setting `"enabled": true`.
3. Configure each server’s command, arguments, and environment variables as needed.
4. Restart the application to load and register MCP tools.

### Static headers for HTTP and SSE servers

In `extensions_config.json`, an environment variable reference must occupy the
entire header value. DeerFlow sends `"Bearer $MCP_DISCOVERY_TOKEN"` literally,
which can cause a `401` during tool discovery.

For bearer authentication, put the full header value in the backend environment.
In `.env`, quote the value so shell scripts preserve the space after `Bearer`.

```dotenv
MCP_DISCOVERY_AUTHORIZATION="Bearer <discovery-token>"
```

Use `"Authorization": "$MCP_DISCOVERY_AUTHORIZATION"` in the server's `headers`
and restart DeerFlow. Use a separate variable for each distinct credential.

## Image results and model capabilities

For a model configured with `supports_vision: false`, image blocks returned by
MCP tools become text placeholders in the model request. This covers standard
`image` blocks, legacy `image_url` blocks, and native OpenAI Responses
`input_image` blocks. Other result text remains available, and the original
images stay in tool messages and checkpoints. Models configured with
`supports_vision: true` continue to receive images. OpenAI Chat Completions
accepts only text in a tool message, so for an OpenAI-compatible model that uses
it, the images go in a user message right after the tool results, marked as tool
output, and the tool message refers to them by number. The stored tool message
keeps the images, and a thread that already holds an image result recovers on
its next turn. The Responses API, Anthropic and native Gemini receive the images
in the tool result. An image stored only as a provider file ID cannot be sent
through Chat Completions, so the tool message gets a text note in its place.
The choice follows langchain-openai's routing for the call, so a built-in tool
such as `{"type": "web_search"}` or a Responses-only setting such as `reasoning`
in the model request keeps the images in the tool result. The middleware sees
the request as it receives it, so a middleware that adds such a tool must run
outside it, for example an SDK extra anchored with
`@Prev(ModelContentCompatibilityMiddleware)`.
Direct SDK factories have no model capability profile, so they get no
placeholders. They move tool images to a user message only when
`RuntimeFeatures(vision=True)` declares a model that accepts images; without
it, tool images stay in the tool message.

When the compatibility middleware rewrites history, the OpenAI Responses API
request replays the projected messages. After a switch to a text-only model,
this lets the provider see the placeholders and surrounding tool text.

## Structured-only tool results

When an MCP tool returns `structuredContent` with an empty `content` list or
only empty/whitespace text blocks (including embedded text resources),
DeerFlow exposes the JSON result as model-visible text, over stdio, HTTP and
SSE. For stdio servers, file references in its string values follow the same
`/mnt/user-data/...` translation as text results. The text is stored with the
tool result, so the tool output budget applies to it like any other result.
The JSON block precedes the original blank blocks, so whitespace cannot crowd
the structured data out of the budgeted preview.
The tool artifact retains the original JSON. Existing nonblank text/media blocks take
precedence over the fallback, and errors follow the usual error handling.

## Tool results without content

A successful tool result with no content at all, such as an MCP tool that
returns `None` without a return annotation, is stored as an empty list. The
model request gets a short note in its place. OpenAI Chat Completions rejects a
tool message with an empty content array, so without the note every later turn
of the thread would fail. The stored tool message keeps the empty list, and
threads that already hold one recover on their next turn.

## Stdio Working Directory

Set `cwd` when a stdio server needs to resolve its entrypoint or data files
relative to a specific directory:

```json
{
  "mcpServers": {
    "local": {
      "type": "stdio",
      "command": "python",
      "args": ["server.py"],
      "cwd": "/absolute/path/to/server"
    }
  }
}
```

The directory must exist on the Gateway host (inside the container for Docker).
Use an absolute path for consistent behavior across launch locations; a
whole-string environment reference such as `"$MCP_SERVER_CWD"` is also supported.
The configured directory applies to discovery and subsequent tool calls.
When `cwd` is omitted, `null`, or an empty string (including an unset environment
reference), discovery inherits the Gateway's working directory and pooled calls
use the thread workspace. HTTP/SSE servers ignore it.
Files created outside the thread's user-data tree are not exposed through the
sandbox/artifact API.

## Execution identity for per-user tools

An embedded client without a caller still stores files under `default`.
Its lead agent and direct Tasks skip personal tools and user-mapped stdio
discovery. Ordinary HTTP/SSE calls with `user_auth` follow the existing
`on_missing` policy for anonymous callers. They deny the call by default or
forward static headers when the operator selects `passthrough`. An explicit
`user_id="default"` selects that user's mapping as usual. Static servers still
work without a caller. The embedded client can reuse a compiled graph for
the same caller. Switching callers or enabling per-user authentication on
a selected server in the configuration file requires a fresh graph.
Anonymous turns also use a separate static stdio session from the named
`default` user, even on the same thread. Hosts still need to isolate
thread history and storage when serving unrelated callers.

Durable `batch_task` workers also keep anonymous execution separate from
the storage bucket. Anonymous items can use shared tools, skip personal
and user-mapped stdio discovery, and retain an anonymous caller for file
checks. A named batch can use the polling graph's personal catalog when
the graph identity matches the execution owner. Otherwise the worker
uses its usual graphless catalog selection. The graph's callbacks and
authentication proof never accompany the selector.
A retry cannot switch between anonymous and named `default`. Automatic
follow-up and workers that require account verification need a named owner.
Older batches retain their recorded owner. Drain pending work and upgrade
all workers together before submitting anonymous batches.

An omitted caller can inherit the current request identity. An explicit
`user_id=None` in run context keeps the turn anonymous even on a reused
worker. Authenticated Agent Server identity still takes precedence.
Model selection (`model:use`), tool filtering, tool calls and sandbox checks pass
`None` to authorization providers for anonymous callers, including when a
direct Task selects a model.
If your policy relied on the storage fallback, review its anonymous rules.
Pass `user_id="default"` only for the named user.
Plugin model tools require a named caller because their handlers receive
a user principal. ACP workspaces use the same storage bucket as the sandbox
in both standalone and embedded graphs. The run context's thread takes
precedence over checkpoint coordinates. Invalid graph workspace IDs stop
the call before process launch.

The SDK captures the caller and
host authentication when the stream first advances. Knowledge providers
receive a verified identity only if it matches that turn's non-anonymous
caller. Resuming or closing the stream under another request cannot change
that proof. Each step restores the host's context before returning control.
An agent credential grant also requires its own execution owner, even if
an anonymous turn shares the same storage bucket.

The embedded client discovers only the caller's enabled personal connections
selected by the agent's `mcp_plugins`. Omitting the list includes all eligible
connections. An empty list skips personal discovery. Explicit installation IDs
must be unique across deployment and personal entries, including disabled ones.
A deployment server takes precedence over a personal server with the same runtime name.

Before reusing a graph, the client rechecks explicit installation IDs even
for anonymous callers. The client and Gateway recheck explicit IDs after
personal discovery and after per-user stdio discovery, even when only the
personal file changed. A duplicate found before per-user discovery prevents
the affected process from starting. A duplicate found during discovery
excludes the ambiguous tool from that turn. If the personal file cannot be
read again, the selection cannot expand, even across a shared discovery
retry, and the graph stays uncached.
Editing an excluded connection leaves discovery and reuse unaffected
unless it changes the selection.

The client pairs deployment tools with their published configuration and
refreshes a cached graph when a selected deployment endpoint changes,
even under the same name. Removing and re-adding a selected stdio server
through the Gateway or another `DeerFlowClient` also refreshes the graph
on the next turn, even if the connection settings are identical. This
includes servers that default to stdio because `type` is empty or omitted
and `transport` is unset.

Before per-user stdio discovery, the client and Gateway reconcile the local
pool with the deployment generation. Reinstalling a server in another worker
therefore replaces its old session even if the shared tools are unchanged.
Only the caller's credential mapping affects that check. Both callers check
stdio bindings before returning tools. The client checks again before graph
reuse. After a local pool reset, the client rediscovers selected shared
stdio tools on the next turn even when the file is unchanged. Healthy
HTTP and SSE tools remain reusable. When the last deployment server is
already disabled, the client and Gateway retire stale deployment state
before acquiring personal stdio bindings.

If a shared server's configuration or stdio generation changes between
successful discovery and graph assembly, the client tries once to rediscover
the affected tools in the same turn. Only servers still selected and eligible
for shared discovery participate. Readers of the same catalog share that
attempt even if it fails, and recheck installation IDs after waiting.
The client checks again after personal and per-user discovery. It can
still refresh a change first detected at either point if it has not
already retried this turn. The client never replays a tool call.

Refreshing changed tools takes priority over retrying an earlier discovery
failure. If discovery fails or another edit interrupts it, the client keeps
only tools with matching configurations and session bindings. An incomplete
graph stays uncached so the next turn can retry missing selected servers.
An unselected failure does not prevent graph reuse. An invalid deployment
`mcpLifecycle` record leaves independently verified personal tools available.
If the agent also selected deployment servers, the client omits the
unverified deployment tools and leaves the graph uncached.

If the deployment file becomes unreadable while discovering personal or
per-user tools, the client and Gateway omit deployment tools for that turn.
Without an explicit plugin filter, independently verified personal tools
remain available. Explicit installation IDs require both files to verify
uniqueness. The client leaves the graph uncached in either case.

Selected personal connection changes and retries after incomplete
discovery take effect on the next turn. A successful empty tool list
and a connection omitted by policy both allow reuse. For privileged
connections the client checks current access before reuse and rebuilds
when the authorized catalog changes. Tool calls still check access.

For standalone graphs, pass the caller in the run context. The legacy
`configurable.user_id` field alone selects storage during graph assembly
and does not supply an MCP caller or authorization principal.

## Per-user stdio credentials

A shared stdio server can authenticate each DeerFlow user through a child-process
variable configured in `user_auth.env_var`.

```json
{
  "mcpServers": {
    "shared-service": {
      "type": "stdio",
      "command": "uvx",
      "args": ["service-mcp"],
      "user_auth": {
        "env_var": "SERVICE_TOKEN",
        "users": {
          "alice": "$ALICE_SERVICE_TOKEN",
          "bob": "$BOB_SERVICE_TOKEN"
        },
        "on_missing": "deny"
      }
    }
  }
}
```

Use the authenticated DeerFlow storage user ID as each `users` key. Credential
values support whole-string `$ENV_VAR` references. The mapping requires an ASCII
environment-variable identifier and `on_missing: "deny"`. Code-loading variables
such as `LD_PRELOAD`, `PYTHONPATH`, `PYTHONSTARTUP`, and `NODE_OPTIONS` are rejected.
For backward compatibility, an older stdio `user_auth` block without `env_var`
does not enable per-user authentication and remains ignored by this feature.

Selected servers are discovered with the authenticated user's credential during
agent assembly. A server that defaults to stdio follows the same credential
rules as an explicit stdio server. If a shared server switches to per-user
authentication, its tools stay out of the shared cache even during a refresh.
An invalid deployment `mcpLifecycle` record blocks credentialed stdio discovery
until the record is repaired. Each run gets its own catalog. An empty MCP
selection launches zero user-authenticated discovery processes. A server
without a mapped credential is skipped while other selected servers remain
available.

Tool calls reload the credential configuration before acquiring a session. They
replace every case-insensitive spelling of the mapped variable in the static
`env`. Sessions are scoped by user, thread, incarnation, and an opaque credential
generation. Every credential change, including a rollback to an earlier value,
creates a fresh session. Removal or an empty resolved value
denies subsequent calls. Changes to the underlying launch configuration require
a new run. Thread deletion closes all credential generations, including sessions
still initializing.

Changing the authentication mode or the exact `env_var` name retires existing
bindings and sessions. ACP delegation forwards ordinary MCP servers and omits
user-authenticated stdio servers because delegated processes receive static
connection settings.

User-scoped stdio credentials cannot currently be combined with `task_toolsets`.

## OpenViking MCP Tools

OpenViking's official server exposes a Streamable HTTP MCP endpoint at `/mcp`.
DeerFlow connects to it through the same generic MCP client used for other HTTP
servers:

```json
{
  "mcpServers": {
    "openviking": {
      "enabled": true,
      "type": "http",
      "url": "http://127.0.0.1:1933/mcp",
      "headers": {
        "X-API-Key": "$OPENVIKING_API_KEY"
      }
    }
  }
}
```

Set `OPENVIKING_API_KEY` to a normal owner-bound OpenViking **USER API key**.
The key determines the OpenViking account and user. Do not use a root/admin
key, trusted mode, or add `X-OpenViking-Account`, `X-OpenViking-User`, or
`X-OpenViking-Actor-Peer` headers for this personal single-owner setup.
`X-API-Key` is used here because DeerFlow expands a whole-string `$ENV_VAR`
value without storing a credential in the checked-in configuration.
If `OPENVIKING_API_KEY` is missing or empty during initialization, OpenViking
authentication fails and DeerFlow skips that MCP server, so no OpenViking tools
appear. Changing only the environment variable does not invalidate DeerFlow's
already-populated, file-signature-based MCP tool cache; after setting or fixing
the key, restart DeerFlow, modify and re-save the extensions config, or call the
MCP cache-reset endpoint at `POST /api/mcp/cache/reset`. In a multi-worker
deployment whose workers share the writable extensions-config directory, that
endpoint publishes a shared generation so every worker refreshes before its
next MCP lookup. The response reports `scope: shared_config` to identify that
transport (it reaches only workers mounting that directory), or `scope: process`
if no config path can be resolved.

OpenViking owns the tool schemas and behavior. DeerFlow performs the standard
MCP initialization and discovery flow, prefixes the discovered names with
`openviking_` by default, and routes calls back through the generic MCP client.
For capability parity with other official OpenViking harnesses, DeerFlow exposes
the native `forget` tool with the other discovered tools. `forget` permanently
deletes a `viking://` URI and should be called only after explicit user
confirmation; DeerFlow does not enforce that confirmation.

Operators who do not want agents to call `forget` can block its default visible
name with DeerFlow's existing guardrail configuration:

```yaml
guardrails:
  enabled: true
  provider:
    use: deerflow.guardrails.builtin:AllowlistProvider
    config:
      denied_tools: ["openviking_forget"]
```

If `tool_name_prefix` is disabled for the OpenViking server, block `forget`
instead.

This explicit tool path is separate from the automatic OpenViking memory backend
configured under `config.yaml -> memory`. Both may be enabled at the same time:
the memory backend handles automatic turn capture and recall, while MCP tools
are model-selected operations.

For Docker, point `url` at the OpenViking address reachable from the Gateway
container, such as `http://openviking:1933/mcp` for a shared Compose network or
`http://host.docker.internal:1933/mcp` for a host-installed server.

## Parallel Search (optional)

The `parallel-search` entry in `extensions_config.example.json` is disabled by
default. To opt in, copy that entry into `mcpServers` in your root
`extensions_config.json`, set `"enabled": true`, and restart DeerFlow. It connects
to `https://search.parallel.ai/mcp` over HTTP and adds Parallel's search and fetch
tools. With DeerFlow's default tool-name prefix, the agent sees
`parallel-search_web_search` and `parallel-search_web_fetch`. Existing search
providers and defaults stay unchanged.

This is a third-party service operated by Parallel.ai. Search calls send
objectives and queries to Parallel; fetch calls send requested page URLs and
any extraction objective. These inputs can contain information from your
conversation, so enable it only if you are comfortable sending that data to
Parallel.

Access is anonymous by default: no API key or authentication headers are needed.
Keep `"User-Agent": "deer-flow"` in the entry's `headers`. This stable,
project-wide identity lets Parallel measure aggregate usage from this
integration to understand adoption and support it; it does not identify an
individual user or installation. Preserve it on search and fetch HTTP requests
if the transport changes. Existing configurations can add the same header.

For higher rate limits, optionally add authorization to the `headers` field of the
`parallel-search` entry in your local `extensions_config.json`:

```json
{
  "headers": {
    "User-Agent": "deer-flow",
    "Authorization": "$PARALLEL_AUTHORIZATION"
  }
}
```

Set `PARALLEL_AUTHORIZATION` in the DeerFlow backend's environment to the full
value `Bearer <your-parallel-api-key>`, then restart DeerFlow. Include `Bearer `
in the environment variable because DeerFlow expands only whole-string
`$ENV_VAR` references, not `Bearer $ENV_VAR`. Keep the actual key out of committed
files. Remove only `Authorization` and restart DeerFlow to return to anonymous
access. See the
[Parallel Search MCP documentation](https://docs.parallel.ai/integrations/mcp/search-mcp)
for details.

## Routing Hints

Use `routing` when an MCP server should be preferred for specific requests, such
as internal database questions that should use a PostgreSQL MCP tool before web
search. Routing hints are soft model guidance: they add a
`<mcp_routing_hints>` prompt section, but they do not forbid other tools. Use
agent-level allow/deny policy for hard restrictions. When deferred schemas are enabled, the model uses tool_search to select a tool explicitly. Keyword mentions, quotes and negation do not automatically promote schemas. The legacy auto_promote_top_k setting is accepted for configuration compatibility and has no automatic effect.

```json
{
   "mcpServers": {
      "postgres": {
         "enabled": true,
         "type": "stdio",
         "command": "npx",
         "args": ["-y", "@modelcontextprotocol/server-postgres", "postgresql://localhost/mydb"],
         "routing": {
            "mode": "prefer",
            "priority": 50,
            "keywords": ["orders", "users", "SQL", "database", "table"]
         },
         "tools": {
            "query": {
               "routing": {
                  "mode": "prefer",
                  "priority": 100,
                  "keywords": ["query database", "orders table", "metrics"]
               }
            }
         }
      }
   }
}
```

- `routing.mode`: `off` disables hints; `prefer` emits hints.
- `routing.priority`: `0` to `100`; higher-priority hints are rendered first.
  This ordering does not select or authorize tools.
- routing.keywords: operator-authored capability descriptions for advisory hints. They are not matched against conversation text to select a tool or infer user intent. Empty keywords emit no hint line.
- `tools.<original_tool_name>.routing`: overrides only the fields explicitly
  set for that tool. The key is the MCP server's original tool name, before the
  `<server>_` prefix added for model binding. If the server-level
  `routing.mode` is `off`, a tool override must set `mode: "prefer"`; setting
  only `priority` or `keywords` still inherits `off` and emits no hint.
- tool_search.auto_promote_top_k: legacy setting; default 3 and accepted range 1..5 remain compatible, but do not expose deferred schemas automatically.


## Tool Name Prefixes

DeerFlow prefixes discovered MCP tool names with `<server_name>_` by default.
This avoids collisions when two enabled servers expose tools with the same
name. A server that already namespaces its own tools can opt out:

```json
{
  "mcpServers": {
    "semantic-scholar": {
      "type": "stdio",
      "command": "uvx",
      "args": ["s2-mcp-server"],
      "tool_name_prefix": false
    }
  }
}
```

With this setting, a server tool named `semantic_scholar_search_papers` keeps
that name instead of becoming
`semantic-scholar_semantic_scholar_search_papers`. The default is `true` for
backward compatibility. Disable it only when every resulting tool name remains
unique across the enabled servers. Stdio tools continue to use DeerFlow's
persistent per-thread session pool regardless of this setting.

Session reuse also requires the same owning event loop. Parallel synchronous
tool calls from the embedded client use separate loops and separate stdio
sessions, so they can finish independently without cancelling a sibling's
connection. They do not share server-side state. The synchronous wrapper closes
its loop after each call; use the asynchronous path on a shared loop when
session continuity is required. Explicit pool cleanup covers all loops for the
selected server/thread scope.

If you manage event loops manually, close the pool or cancel and await its owner
tasks before closing their loop. Calling `loop.close()` with pending owners
prevents transport teardown and completion callbacks. Abandoned live-registry
records can be removed by LRU eviction or explicit cleanup, but those operations
cannot finish transport cleanup on a loop that has already closed.

## Server Timeouts

Two independent settings bound stdio MCP servers and durable HTTP/SSE task
calls. `session_init_timeout` covers server bring-up — tool discovery
(subprocess spawn + `initialize` + `tools/list`) and persistent-session
initialization — plus ephemeral HTTP/SSE task-session connection setup and
initialization under a single deadline. This includes waiting for an SSE
`endpoint` event. Once initialization succeeds, this deadline is disabled;
the tool call uses its independent `tool_call_timeout`.
The initialization timeout defaults to 60s so a hung server (e.g. `npx` blocked
on a package download, or a server that never answers `initialize`) cannot block agent construction or
the task poller indefinitely. Set it to `null` to disable:

```json
{
   "mcpServers": {
      "github": {
         "enabled": true,
         "type": "stdio",
         "command": "npx",
         "args": ["-y", "@modelcontextprotocol/server-github"],
         "env": {
            "GITHUB_TOKEN": "$GITHUB_TOKEN"
         },
         "session_init_timeout": 60,
         "tool_call_timeout": 60
      }
   }
}
```

`tool_call_timeout` limits each individual stdio tool call in seconds. Ordinary
durable-task submit/status/cancel calls also honor it for `http` and `sse`
servers, independently of transport idle timeouts, so a live connection that
never returns the matching MCP response cannot stall the task poller. Other
`http` and `sse` tools continue to use transport-level timeouts.

## Filesystem MCP Servers

DeerFlow already provides built-in file tools for thread-scoped workspace access.
Do not add an MCP filesystem server for the same DeerFlow workspace. The
overlapping file tools use different path semantics, which can make LLM tool
selection and file access behavior unstable.

DeerFlow does not currently adapt the MCP Roots mode for filesystem servers. In
particular, it does not publish per-thread MCP roots or map DeerFlow sandbox
paths such as `/mnt/user-data/...` to paths accepted by
`@modelcontextprotocol/server-filesystem`. Use DeerFlow's built-in file tools
for DeerFlow workspace files.

## Durable Background Tasks with Ordinary MCP Tools

An MCP server can expose a fast `submit` tool plus `status` and `cancel` tools
for long-running work. DeerFlow keeps the remote task ID in SQL and polls it
outside the Agent run, so the model does not have to remember or repeatedly
send that ID.

Enable the restart-required runtime in `config.yaml`:

```yaml
mcp_tasks:
  enabled: true
  poll_interval_seconds: 5
  lease_seconds: 120
  max_concurrent_polls: 8
```

Then bind exact remote tool names in `extensions_config.json`. These names are
the server's raw names, before DeerFlow adds any `<server_name>_` prefix:

```json
{
  "mcpServers": {
    "report-service": {
      "enabled": true,
      "type": "http",
      "url": "https://reports.example.com/mcp",
      "session_init_timeout": 60,
      "tool_call_timeout": 60,
      "task_toolsets": [
        {
          "name": "report-generation",
          "submit_tool": "submit_report",
          "status_tool": "get_report_status",
          "cancel_tool": "cancel_report"
        }
      ]
    }
  }
}
```

The three remote tools must use MCP `structuredContent`; ordinary text blocks
are never parsed as a task protocol:

- `submit_report(<business arguments>)` returns
  `{"task_id":"remote-123","status":"running"}` quickly.
- `get_report_status({"task_id":"remote-123"})` returns a status from
  `running`, `input_required`, `completed`, `failed`, or `cancelled`. It may
  also return `result`, `result_artifact` (`uri` plus `mime_type`), `error`,
  `error_code`, `input_required`, and a finite positive
  `poll_after_seconds`. DeerFlow caps that remote scheduling hint at 24 hours.
- `cancel_report({"task_id":"remote-123"})` is idempotent and returns the
  actual terminal status: `cancelled`, `completed`, or `failed`.

For the status tool, `isError: true` means that the status call itself failed;
DeerFlow records a bounded snippet of its first text content block and retries
with capped exponential backoff. It does not infer that the remote task failed,
because MCP tool errors do not distinguish transient from permanent conditions.
A server must report a permanent remote-task failure through a normal tool
result (`isError: false` or omitted) whose `structuredContent` contains
`status: "failed"` and an optional `error`. This distinction lets a temporary
server or network outage recover without terminalizing work that may still be
running remotely.

Persisted task errors are capped at 4,000 characters. An `input_required`
payload must be valid JSON no larger than 64 KiB; an oversized or invalid
payload is treated as a permanent protocol failure instead of being truncated
into a different question. `result_artifact` must likewise serialize as JSON
within 64 KiB; it is a small external reference, not a second result channel.
Remote task IDs and task names are limited to 255 characters, and a task-enabled
server name is limited to 128 characters, matching the durable SQL schema on
both SQLite and PostgreSQL.

`error_code: "task_not_found"` is a permanent failure. Network and transport
errors remain retryable with capped exponential backoff; the query API reports
`tracking_degraded` after repeated failures. Oversized JSON results are not
cut into invalid JSON: DeerFlow stores a text preview, marks
`result_truncated`, and preserves any external `result_artifact` reference.

Only submit remains in the Agent's normal tool list. Status and cancel are
runtime-internal. Query the current thread through:

- `GET /api/threads/{thread_id}/mcp-tasks`
- `GET /api/threads/{thread_id}/mcp-tasks/{task_id}`

Task toolsets require `database.backend: sqlite` or `postgres`; startup fails
instead of falling back to a synchronous submit when persistence or the task
runtime is disabled. Restart recovery also requires the remote service to keep
the task alive and recognize its ID after DeerFlow reconnects. Status and cancellation calls renew their control lease while executing and saving their result; the lease duration is a crash-recovery window, not a tool-call timeout. See [control-call leases](mcp-control-leases.md) for ownership loss, cancellation cleanup, and SQLite claim serialization. A stdio server
must therefore persist its own tasks; multi-instance deployments should
normally use an independently running HTTP/SSE service.

For deployment servers, DeerFlow saves a destination fingerprint with each
task. HTTP and SSE use the transport and exact URL. Stdio uses the configured
command, arguments, working directory and environment, before adding the
thread workspace. Changing an HTTP credential or a timeout alone preserves
the binding. Keep the same remote task namespace behind that destination.
DeerFlow cannot detect a different backend or tenant behind an unchanged URL.

If the destination changes or cannot be verified, polling and cancellation
mark the local task as failed without contacting the replacement. The original
remote job may still be running. Before upgrading, finish or cancel outstanding
deployment tasks created without a destination fingerprint. Personal server
names and agent credential references already bind their destinations.

A task-enabled server that fails or times out during tool discovery is skipped
like any other MCP server: its submit tool is absent, other servers keep their
tools, and the server returns on the next MCP tool reload. After the server
recovers, an administrator can force that reload with the cache-reset endpoint
(`POST /api/mcp/cache/reset`, described above) instead of editing the config or
restarting the Gateway; a config change or restart also reloads it. A server
that answers discovery without one of its configured raw tools is a
configuration error. This blocks initial discovery. During a selective
retry, the embedded client keeps the previously available tools.

For deployment-level HTTP/SSE servers with `task_toolsets`, discovery, ordinary
tool calls, and background submit/status/cancel calls share the cached access
token, rotated refresh token, and loop-independent refresh-completion signal for
one Gateway process lifetime. A thread lock protects only short state transitions;
callers waiting for refresh completion suspend on their own event loops.
Tool-cache resets and rediscovery keep that state. Token rotation does not
modify the parsed configuration or trigger the startup-snapshot drift guard;
real operator configuration changes still require a restart.

This state is never written back to `extensions_config.json` or an environment
variable. With a SQL database, a `refresh_token` connection's tokens are also kept
in the shared `mcp_oauth_tokens` table, so a restarted Gateway and its peers
continue the rotated chain (see
[Refresh-token rotation](#refresh-token-rotation-across-restarts-and-replicas)).
Personal MCP connections remain owner-scoped and do not use this deployment
state, even if their runtime names match a deployment server. A personal
server's runtime name is derived from its complete definition, so editing,
disabling, or deleting it while a task is in flight leaves the persisted task
handle unresolvable. That task fails permanently with the connection error
instead of retrying forever; if the user had requested cancellation, it also
ends as `failed` because the remote task can no longer be reached. Restoring
the same definition does not revive an already terminal task.

On a static stdio server, ordinary calls and durable submit, status and
cancel calls reuse the same live session for the same caller, thread
incarnation and event loop. New tasks record whether the caller was anonymous
so a worker can select the correct session even when the storage owner is
`default`. Older records keep their stored owner. A restart or another event
loop opens a new session, so the server must still persist its task handles.
Remote task IDs must be unique per server and storage owner across sessions
and threads. This includes anonymous and named `default` calls that share a
storage bucket. DeerFlow rejects a duplicate ID without cancelling the
original task.
If the server starts requiring owner credentials, outstanding anonymous tasks
fail without using the named user's credentials. Check anonymous task status
with `list_background_tasks` in an anonymous turn. Listing and cancellation
separate anonymous and named tasks even on the same thread. The Gateway
requires an owner to launch a notification run, so it marks anonymous
notifications as `dead_letter` and leaves the task result intact.
Upgrade all workers together before accepting anonymous tasks.
Existing named-only repositories keep their list and cancel signatures,
including for the named `default` account. To accept anonymous work, custom
repositories must declare an `anonymous` keyword on both `list_by_thread`
and `request_cancel` and filter by it before pagination or cancellation.
Wrappers can preserve the signature with `functools.wraps`. The service
rejects unsupported anonymous work before contacting the remote server.
The built-in SQL repository supports both caller types.

When `user_auth` is enabled on an HTTP/SSE server, submitting a durable
task requires an identified caller, even with `on_missing: "passthrough"`.
DeerFlow rejects anonymous submissions before contacting the remote tool.
Submission uses the execution owner's mapping even when a different host
user invokes the tool with an explicit runtime. Background status and
cancellation use that same owner's configured credential, including after
a Gateway restart. Driving a worker from another request does not transfer
that request's authentication.
Only the user ID is carried from the task record; no request credential is stored.
An unmapped owner remains denied unless `user_auth.on_missing` is `passthrough`.
Request-scoped secrets from a particular Agent run are not durable task
credentials and are unavailable to later background polls; use configured
authentication for a task toolset. `headers_from_context` follows the same
rule. Submit uses the explicit tool runtime's request headers, even if a
different run invokes the tool. A missing key follows `on_missing` without
borrowing a value from the outer run. Status and cancel polls skip those
headers and authenticate with the server's
static/OAuth credentials or the owner's configured `user_auth` credential — so
`headers_from_context.on_missing: "deny"` guards the submit but not
those polls. Declaring both on one server logs a warning at startup.
When a request header overrides `user_auth` on submit, ensure that both
credentials can access the same remote task. If the background credential
cannot access it and the status tool returns a normal structured
`error_code: "task_not_found"` result, the task becomes permanently `failed`,
not a retryable authentication error.
Restart DeerFlow after changing
`mcp_tasks`, `task_toolsets`, `mcpInterceptors`, or any connection,
authentication, transport, or timeout setting on a task-enabled server.
DeerFlow rejects task-tool reloads that no longer match the Gateway's startup
snapshot instead of discovering tools with new settings while the background
poller still calls the old endpoint. Agent-facing description/routing changes
and changes to servers without task toolsets remain hot-reloadable.

## OAuth Support (HTTP/SSE MCP Servers)

For `http` and `sse` MCP servers, DeerFlow supports OAuth token acquisition and automatic token refresh.

- Supported grants: `client_credentials`, `refresh_token`
- Configure per-server `oauth` block in `extensions_config.json`
- Secrets should be provided via environment variables (for example: `$MCP_OAUTH_CLIENT_SECRET`)

Example:

```json
{
   "mcpServers": {
      "secure-http-server": {
         "enabled": true,
         "type": "http",
         "url": "https://api.example.com/mcp",
         "oauth": {
            "enabled": true,
            "token_url": "https://auth.example.com/oauth/token",
            "grant_type": "client_credentials",
            "client_id": "$MCP_OAUTH_CLIENT_ID",
            "client_secret": "$MCP_OAUTH_CLIENT_SECRET",
            "scope": "mcp.read",
            "refresh_skew_seconds": 60
         }
      }
   }
}
```

### Refresh-token rotation across restarts and replicas

Providers such as Auth0, Okta and Google rotate refresh tokens: every refresh
returns a new one and invalidates the old one. With `database.backend: sqlite`
or `postgres`, the Gateway keeps each `refresh_token` connection's latest access
token and refresh token in the `mcp_oauth_tokens` table (migration
`0047_mcp_oauth_tokens`), encrypted with `DEER_FLOW_CREDENTIALS_KEY` (see
[CONFIGURATION.md](CONFIGURATION.md#credentials-encryption-key-deer_flow_credentials_key)):

- A restart, a tool-cache reset, or a later run of a personal connection
  continues from the stored chain instead of the configured `refresh_token`.
- Gateway replicas share one chain. Before refreshing, a replica re-reads the
  row and uses a peer's still-valid access token. Otherwise it claims the
  refresh with a 30-second lease, so only one replica calls the token endpoint
  and the others wait for its result. The holder renews the lease through
  the token request and the database write. The request has a 120-second
  limit and holds no row lock.
- Cancelling a run that owns the refresh lets the Gateway finish the request
  and save any rotated tokens before the run exits. The cancelled run never
  calls the tool. Runs waiting for that refresh can cancel immediately.
  If cancellation arrives while acquiring the lease, DeerFlow releases
  any newly acquired lease without starting a token request.
- If the database fails to save the new tokens, the Gateway retries the write
  once under the same lease. It never repeats the token request for this retry.
  Each write, lease renewal and release caps PostgreSQL statement time or
  SQLite lock waits at two seconds, respecting shorter database limits.
- If both writes fail, the current token manager keeps the new tokens and
  retries on later calls. If that manager is discarded before it can save
  them, a later discovery may still need a new refresh token.
- A stored access token is reused only by processes that request it the same
  way (`extra_token_params` such as `resource`, and the response-field
  settings). After such a change the next request refreshes from the stored
  refresh token instead, so the chain is kept.
- The configured `refresh_token` is only the seed. The row records which
  `token_url`, `client_id`, `grant_type`, `scope`, `audience` and seed it
  continues (as a SHA-256 fingerprint). After you change any of them, the next
  refresh starts again from the configured value. To recover from a revoked
  chain (`invalid_grant`), configure a new `refresh_token`; changing only
  `client_secret` keeps the stored chain.
- Personal connections get one row per owner, keyed by their runtime name.
  Editing a personal connection changes that name, so it starts again from its
  configured refresh token. Saving a configuration deletes the rows of the
  connections it no longer has: an edited or deleted personal connection, or a
  deployment server removed through the MCP configuration API (a server removed
  by hand-editing `extensions_config.json` is dropped on the next API save).
  Disabling a connection keeps its row, so re-enabling it continues the chain.
- When the provider rejects the refresh token (`invalid_grant`), the tool call
  fails with an error that names the server and asks for a new refresh token.
  If the instance fell back to the seed because it could not decrypt the chain
  another instance stored, the error also says that every instance needs the
  same `DEER_FLOW_CREDENTIALS_KEY`.
- `client_credentials` tokens are not stored; each process requests its own.
- Without a token store (`database.backend: memory` or an embedded
  `DeerFlowClient`), discovery reuses in-memory rotations for the same owner,
  server and connection settings. Cancellation skips a queued refresh
  and lets an in-flight one finish within the 120-second request limit.
  The session pool retains the 128 most recent connections alongside those
  still in use. Eviction, a pool reset or a restart can require a new seed.
- If the credentials key cannot be loaded, only callers sharing the same
  token manager state can reuse an in-memory rotation.
  If the database cannot be read or written, the refresh
  fails instead of consuming a refresh token that nothing records; a still-valid
  access token keeps working.
- A declared multi-instance deployment (`deployment.multi_instance: true`) with
  an enabled `refresh_token` OAuth server refuses to start without a shared
  `DEER_FLOW_CREDENTIALS_KEY`. Personal OAuth connections are saved at runtime,
  so that startup check cannot see them; set the variable on every
  multi-instance deployment that uses them.

## Per-agent credentials (deployment HTTP servers)

For a shared HTTP MCP server, an administrator can grant a different OAuth
service account to each custom agent. The Gateway admits an owner and an
approved agent definition; changing a client-supplied `agent_name` or creating
a same-named agent in another account does not grant credentials.

Enable enforcement on the deployment server in `extensions_config.json`:

```json
{
  "mcpServers": {
    "ticketing": {
      "type": "http",
      "url": "https://ticketing.example/mcp",
      "headers": {"Authorization": "$MCP_DISCOVERY_AUTHORIZATION"},
      "agent_auth": true
    }
  }
}
```

Tool discovery still uses the server's
[static headers](#static-headers-for-http-and-sse-servers) or server-level OAuth.
Use a discovery credential limited to listing tools. Calls to a protected
server always require an agent grant; there is no passthrough to discovery
credentials. Default Lead, bootstrap runs and owners without a matching grant
cannot call its tools. Personal MCP connections cannot enable this feature.

Enabling protection also denies calls through tools issued before the change;
start a new run to discover tools with the current authentication chain. Editing
a server preserves `agent_auth` when the field is omitted, including on the
single-server replacement endpoint. Disabling protection requires explicit
`agent_auth: false`.

Keep the grants in operator-owned `config.yaml`, separately from the
API-writable server configuration:

```yaml
mcp_agent_auth:
  research-tickets:  # Stable binding ID; durable tasks retain this reference.
    server: ticketing
    agent: research-bot
    owners: ["alice-user-id", "bob-user-id"]
    definition_digests: ["<approved 64-character SHA-256 digest>"]
    oauth:
      grant_type: client_credentials
      token_url: https://idp.example/realms/work/protocol/openid-connect/token
      client_id: research-bot
      client_secret: $RESEARCH_BOT_CLIENT_SECRET
      scope: tickets.read
```

This first version supports explicit owner IDs and OAuth `client_credentials`
on deployment-managed HTTP servers. An owners list lets a GitOps job maintain
membership for identical per-user copies. Wildcards, group matching, static
per-agent tokens and refresh-token grants are not supported. Enabled bindings
must not overlap for the same server, agent and owner.

### Runtime grants

A use case deployed by CI changes its definition digest with every release,
and a sync job that copies one agent into many accounts changes the owners
with every member. With the grants in `config.yaml`, each such change is a
configuration rollout. Declare the binding with `grants: runtime` to keep the
server and OAuth client in `config.yaml` and let an administrator maintain the
owners and digests through the Gateway API instead:

```yaml
mcp_agent_auth:
  research-tickets:
    server: ticketing
    agent: research-bot
    grants: runtime  # owners and definition_digests come from the admin API
    oauth:
      grant_type: client_credentials
      token_url: https://idp.example/realms/work/protocol/openid-connect/token
      client_id: research-bot
      client_secret: $RESEARCH_BOT_CLIENT_SECRET
```

A runtime binding admits nobody until it has a grant, and `config.yaml` must
not list owners or digests for it. Grants are stored with the same backend as
custom agents (`agent_storage.backend`: the database, or one JSON file per
binding under the data root). All routes require an administrator; PATs are
not accepted.

| Method and path | Effect |
|---|---|
| `GET /api/mcp/agent-auth` | Every binding with the owners and digests in force, then retired grants; never the OAuth settings |
| `GET /api/mcp/agent-auth/{binding}` | One binding |
| `GET /api/mcp/agent-auth/{binding}/definition-digest?owner=<user id>` | The digest of that user's stored copy of the agent, computed as run admission does |
| `PUT /api/mcp/agent-auth/{binding}/grants` | Replace the grant: `{"owners": [...], "definition_digests": [...]}` |
| `DELETE /api/mcp/agent-auth/{binding}/grants` | Remove the grant; the binding admits nobody. Also removes a retired grant |

A write to a `grants: config` binding returns 409, as does a grant whose owners
another enabled binding already covers for the same server and agent. A stored
grant covers its owners for the agent and server it was approved for even when
it is `stale` or `retired`, because rolling `config.yaml` back makes it current
again; delete it to release them.

Changes apply without a restart. The next run admits against the new owners
and digests, and every protected call rechecks the owners, so removing an
owner denies that owner's next call, poll or cancellation. Removing a digest
stops new runs of that definition; runs and durable tasks already admitted
keep the definition version they started with. If the grant store cannot be
read, admission and calls are denied.

A `PUT` records what the grant is approved for: the binding's agent and
server, the server's destination (transport and URL) and its OAuth client
(every OAuth setting except the secret). If `config.yaml` later changes any of
them, the stored grant admits nobody and the API reports it with
`"approval": "stale"` until an administrator replaces it. Rotating the client
secret of the same account keeps the grant. `approval` is otherwise `current`
(the grant is in force), `none` (no grant), `config` (`grants: config`) or
`retired`: the binding was removed from `config.yaml` and the grant is still
stored, shown with the agent and server it was approved for.
A binding moved to `grants: config` while its runtime grant is still stored
also returns that grant as `stored_grant` (the server and agent it was
approved for, its owners and digests): it admits nobody but keeps those
owners reserved until it is deleted.

A deploy pipeline adds the new digest right after it deploys (read it from the
deploy account's copy with `definition-digest`, after reviewing that copy),
then removes the old one once every copy is updated. A membership sync replaces
the owners.

### Approve a definition

Generate the digest in the Gateway environment with the same DeerFlow version
and data root, after reviewing the stored agent:

```bash
uv run --no-sync --project backend python - alice-user-id research-bot <<'PY'
import sys
from deerflow.config.agents_config import load_agent_config, load_agent_soul
from deerflow.mcp.agent_auth import agent_definition_digest

owner, name = sys.argv[1:]
config = load_agent_config(name, user_id=owner)
if config is None:
    raise SystemExit("Agent not found")
print(agent_definition_digest(config, load_agent_soul(name, user_id=owner)))
PY
```

The versioned digest covers the parsed `AgentConfig` and the exact SOUL text.
The Gateway verifies these at run admission and assembles the run from that
same in-memory snapshot. Editing either invalidates admission until an
administrator approves the new digest. Editing an agent does not edit its
grant. For rolling syncs, the binding can temporarily allow both old and new
digests, then remove the old one after copies have been updated.

The digest does not attest dynamic tool schemas, skill file contents, remote
data or the model's behavior. Review the approved tool/skill selections and
enforce service-account permissions at the MCP service. Operator-controlled
custom interceptors remain trusted code.

### Delegation, tasks and revocation

Ordinary subagents inherit the calling agent's grant, even if a child has its
own name or binding. Durable subagent batches and ordinary MCP background
tasks store only nonsecret binding/definition references, then restore that
identity after worker recovery. A new definition rollout does not switch an
existing task's service account or break its status/cancel calls.

References also bind the MCP transport and exact URL. Changing that destination
invalidates existing references, including after a Gateway restart; old tasks
cannot send their account's credential to the replacement endpoint. References
without a destination fingerprint are refused rather than upgraded implicitly.

Each call checks the current operator grant, including when the access token
is cached. Disable/delete the binding or remove an owner to deny subsequent
calls, polls and cancellations. A call already sent cannot be recalled.
Changing the OAuth endpoint, client, scope or audience also invalidates old
references; rotating the same account's client secret keeps them valid and
refreshes the cache. Missing grants or failed token acquisition never fall
back to user or server credentials.

Grant edits are hot-reloaded independently of the server connection snapshot;
runtime grants need no reload at all.
As with other task-tool connection settings, changing the server's
`agent_auth` flag requires a Gateway restart when it has `task_toolsets`.
Environment secrets are resolved at configuration load; roll out a config
reload or restart when rotating them. Access tokens are cached in process by
server, binding and credential configuration, using the existing OAuth expiry
and refresh logic. Logs identify the server, agent, owner and binding without
logging credential values.

Config loading rejects enabled `user_auth` on protected servers and any enabled
`headers_from_context` mapping of `Authorization`, regardless of header casing.
Non-auth context headers can still be forwarded on foreground calls.

## Request-Scoped Headers (HTTP/SSE MCP Servers)

When the credential is chosen by the *caller* rather than by the operator —
multi-tenant gateways, per-run API keys, one shared MCP server fronting several
environments — declare a `headers_from_context` block instead of registering one
MCP server per credential.

Each entry maps an HTTP header name to a key of the run request's
`config.context.secrets` carrier:

```json
{
   "mcpServers": {
      "shared-api": {
         "enabled": true,
         "type": "http",
         "url": "https://mcp.example.com/mcp",
         "headers": { "Authorization": "$MCP_DISCOVERY_AUTHORIZATION" },
         "headers_from_context": {
            "enabled": true,
            "headers": {
               "X-Tenant-Id": "tenant_id",
               "Authorization": "tenant_token"
            },
            "on_missing": "deny"
         }
      }
   }
}
```

The caller supplies the values on each run request:

```json
{
  "config": {
    "context": {
      "secrets": {
        "tenant_id": "acme",
        "tenant_token": "Bearer <request-scoped credential>"
      }
    }
  }
}
```

- The config file stores **names only**, never a credential, so the block is
  returned unmasked by `GET /api/mcp/config`. The values travel out-of-band with
  each run and are stripped from persisted run configuration, API responses, and
  trace payloads.
- Startup tool discovery uses the server's
  [static headers](#static-headers-for-http-and-sse-servers). A mapped header
  replaces the static one for that tool call, as shown above for
  `Authorization`. Header names are matched case-insensitively, so a mapped
  `Authorization` still replaces a static `authorization` instead of putting a
  second copy of the field on the wire. Mapping one header under two spellings
  is rejected at config load.
- `on_missing` defaults to `"deny"`: if the run carries no value for a mapped
  key, the tool call fails with an actionable error rather than falling back to
  the discovery credential — which in a multi-tenant deployment would send one
  tenant's request under another tenant's authority. Set `"passthrough"` to opt
  out and forward the static headers instead.
- A value that cannot be sent as an HTTP header — a stray newline picked up
  when reading a token from a file, leading/trailing whitespace, characters
  outside ASCII — is always denied, regardless of `on_missing`. The error
  names the offending key but never repeats the value; without this check a
  newline or stray whitespace would reach h11, whose rejection echoes the full
  credential into a model-visible tool error. The same check covers every other
  way a value reaches these headers: `user_auth`, the OAuth token returned by
  the token endpoint, and the static `headers` in the config file.
- Precedence for a server declaring several sources: static `headers` <
  `oauth` < `user_auth` < `headers_from_context`. Protected `agent_auth` servers
  reject competing built-in auth sources as described above.
- `sse`/`http` only. A stdio server has no HTTP headers; declaring the block
  there logs a warning and is ignored.
- Durable background tasks are the one exception, and only half of one: a
  `task_toolsets` submit is awaited inside the Agent run and carries these
  headers, but the status and cancel polls run after that run ends, so they skip
  them and use configured static/OAuth credentials or the persisted owner's
  `user_auth` credential, or the admitted agent binding on `agent_auth` servers.
  See *Durable Background
  Tasks* above.

Use `user_auth` instead when the credential belongs to a configured DeerFlow
user rather than to the individual request.

## Custom Tool Interceptors

You can register custom interceptors that run before every MCP tool call. This is useful for injecting per-request headers (e.g., user auth tokens from the LangGraph execution context), logging, or metrics.

Declare interceptors in `extensions_config.json` using the `mcpInterceptors` field:

```json
{
  "mcpInterceptors": [
    "my_package.mcp.auth:build_auth_interceptor"
  ],
  "mcpServers": { ... }
}
```

Each entry is a Python import path in `module:variable` format (resolved via `resolve_variable`). The variable must be a **no-arg builder function** that returns an async interceptor compatible with `MultiServerMCPClient`’s `tool_interceptors` interface, or `None` to skip.

**Lifecycle.** Builders run once per enabled MCP server, not once per discovery.
Tool discovery is server-scoped, so every server gets its own interceptor instance built
from a single-server configuration view, and a stateful interceptor (a counter, a cache,
a rate limiter) only ever observes that server's calls. Do not rely on one instance being
shared across servers. The built-in OAuth, agent, user and context-header interceptors are
unaffected: they resolve everything per `request.server_name`. Servers that are not
discovered never run their builder.

Example interceptor that injects an authorization header from the request-scoped
LangGraph secret context. For a plain header mapping prefer the declarative
`headers_from_context` block above; write an interceptor when the header value
needs logic (signing, exchanging the secret for another token, routing on the
tool name):

```python
from deerflow.runtime.secret_context import extract_request_secrets


def build_auth_interceptor():
    async def interceptor(request, handler):
        runtime = getattr(request, "runtime", None)
        secrets = extract_request_secrets(getattr(runtime, "context", None))
        token = secrets.get("MCP_AUTH_TOKEN")
        if token:
            request = request.override(
                headers={**(request.headers or {}), "Authorization": f"Bearer {token}"}
            )
        return await handler(request)

    return interceptor
```

Read the run context from `request.runtime`, not from
`langgraph.config.get_config()`. The context is carried on the LangGraph
runtime, not on the `RunnableConfig` propagated to child runnables, so
`get_config().get("context")` is `None` inside a tool call. LangGraph's tool
node injects the runtime into any tool parameter named `runtime`, which is how
both the pooled stdio wrapper and `langchain-mcp-adapters`' HTTP/SSE tool
receive it. When the call originates outside a tool node, fall back to
`langgraph.runtime.get_runtime()` (see
`deerflow/mcp/context_headers.py::_current_runtime`). Durable status and cancel
calls run outside the polling graph. Both runtime sources are absent there,
so handle the missing runtime explicitly. The ordinary task driver supplies
the stored owner for implicit user and storage lookups, including for static
connections. Anonymous tasks use the default storage bucket without a named
user. Inline submission still has access to the submitting run.

Custom callers for the ordinary task driver can declare an optional
`submit_runtime` keyword parameter to receive the live runtime on submission.
A wrapper that accepts only `**kwargs` may forward to an older caller, so
the driver requires the explicit parameter or a signature preserved with
`functools.wraps`. The driver never retries a submission on a signature error.

Supply the credential on each run request through `config.context.secrets`:

```json
{
  "metadata": {"source": "my-client"},
  "config": {
    "context": {
      "secrets": {"MCP_AUTH_TOKEN": "<request-scoped credential>"}
    }
  }
}
```

Both `metadata.auth_token` and `config.metadata.auth_token` are rejected with HTTP 422 at run admission and are never supported
interceptor paths. Do not put credentials in either metadata surface; use
`config.context.secrets`, whose values remain available to the live interceptor
but are removed from persisted and API-visible run configuration copies.

- A single string value is accepted and normalized to a one-element list.
- Invalid paths or builder failures are logged as warnings without blocking other interceptors.
- The builder return value must be `callable`; non-callable values are skipped with a warning.

### Migrating legacy MCP credentials

Deployments that previously sent `metadata.auth_token` or `config.metadata.auth_token` must:

1. Update the caller and interceptor to use `config.context.secrets` as shown
   above.
2. Rotate the exposed credential before resuming authenticated MCP traffic.
3. Locate and remove every retained legacy copy according to the deployment's
   retention policy, including database rows, run events, application or proxy
   logs, snapshots, exports, and backups.

Current history APIs hide legacy `metadata.auth_token` and `config.metadata.auth_token` values, but hiding a response does not erase
material already retained by those systems. Restarting or upgrading DeerFlow does
not rotate credentials or perform historical cleanup; operators must complete
both actions explicitly.

### Browser authorization for deployment MCP

An operator can opt a Streamable HTTP server into per-user browser authorization
by setting its `user_oauth` block in `extensions_config.json`. Register the
exact public Gateway callback URL `/api/mcp/user-oauth/callback` with the
provider before enabling the server. Configure access logs to omit the query
string for this callback, which carries the one-time code and state.

```json
{
  "mcpServers": {
    "tickets": {
      "type": "http",
      "url": "https://mcp.example.com/mcp",
      "user_oauth": {
        "issuer": "https://identity.example.com",
        "client_id": "deerflow",
        "client_secret": "$TICKETS_OAUTH_CLIENT_SECRET",
        "redirect_uri": "https://deerflow.example.com/api/mcp/user-oauth/callback",
        "scope": "tickets:read"
      }
    }
  }
}
```

Omit `client_secret` for a registered public client. The authorization server
must support authorization code with S256 PKCE and publish MCP resource and
authorization server metadata. Discovered authorization and token endpoints
must share the configured issuer origin. For explicitly trusted private MCP or
issuer addresses, set `allow_private_addresses: true` in `user_oauth`; both
origins still require HTTPS. Local browser callbacks may use loopback HTTP.

Sign in and open **Capability Center → Tools & integrations → My MCP connections** to connect
or disconnect your account. Browsing and invoking the tools uses your upstream
permissions. An existing conversation picks up the connection on the next
run. Disconnect takes effect before the next dispatch, including in existing
runs on another Gateway. A request already accepted by the remote server
may finish. If an operator disables the server or removes its browser authorization
configuration, you can still disconnect your saved grant in My MCP connections.
Foreground lead-agent chat supports these connections. Subagents,
scheduled runs, IM, and other background runs use their existing credential modes.

This mode requires SQLite or PostgreSQL and the existing credentials key.
Multiple Gateway hosts need shared PostgreSQL and the same credentials key.
A server using browser authorization has a single authorization source: omit
`agent_auth`, `user_auth`, deployment `oauth`, any static or per-request
`Authorization` header, and durable MCP task toolsets for that server. Increase
`grant_revision` when deliberately invalidating grants, including if an old
issuer or server configuration is restored.

## Tool Discovery Cache

Deployment servers that do not require a browser grant use a shared discovery
cache keyed by server name. Entries contain the tools, server configuration
snapshot, normalized interceptor chain, and any pooled stdio session binding.
Browser-authorized tools are discovered for the signed-in user within each run.

- **Concurrency.** Each server starts tool discovery as soon as its own initial
  OAuth lookup finishes. Servers without OAuth can start immediately. The
  cache waits for the discovery batch to finish and publishes successful
  results in configuration order, regardless of which server responded first.
- **Reuse.** On every (re)initialization, a server's cached tools are reused only
  when its configuration snapshot and global interceptor chain are unchanged
  *and* it still owns the process's current binding. The chain is checked against
  each entry's published wrappers, including after a failed initialization attempt
  or an edit between reconciliation and initialization. An unchanged server keeps
  the exact same tool objects and is not re-discovered, so it does not re-fetch
  OAuth headers or respawn its stdio process. Only changed servers are re-discovered.
- **Invalidation.** Editing a server's configuration (connection, description,
  routing, tool prefixes, ...) drops that server's entry; deleting or disabling a
  server drops it; an explicit cache reset or a shared reset marker clears every
  server. Reordering servers only changes the flattened tool order.
- **Failure handling.** A server whose discovery fails is left absent for that
  pass and its previous entry is dropped, while healthy servers still publish. If
  *every* enabled server fails, initialization is aborted rather than publishing
  an empty tool set, and the next call retries. A server that legitimately
  returns zero tools is cached as a successful empty result and is not
  re-discovered.
- **Remote tool changes.** The cache is configuration-driven: a remote MCP server
  that changes its `tools/list` response without a configuration change is not
  picked up automatically. Use `POST /api/mcp/cache/reset` (or disable/re-enable
  or edit the server) to force re-discovery, which the shared reset marker
  propagates to every worker mounting the same config directory.

Because reuse is scoped to one server, changing only one server never re-discovers,
re-authenticates, or restarts the others.

## How It Works

MCP servers expose tools that are automatically discovered and integrated into DeerFlow’s agent system at runtime. Once enabled, these tools become available to agents without additional code changes.

## Example Capabilities

MCP servers can provide access to:

- **Databases** (e.g., PostgreSQL)
- **External APIs** (e.g., GitHub, Brave Search)
- **Browser automation** (e.g., Puppeteer)
- **Custom MCP server implementations**

## Learn More

For detailed documentation about the Model Context Protocol, visit:  
https://modelcontextprotocol.io
