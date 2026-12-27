# OpenSandbox backend

Runs DeerFlow sandboxes on [OpenSandbox](https://github.com/opensandbox-group/OpenSandbox),
using the synchronous Python SDK behind DeerFlow's `Sandbox` and
`SandboxProvider` contracts.

## Installation and configuration

Install the optional SDK:

```bash
pip install "deerflow-harness[opensandbox]"
```

The published backend images include the OpenSandbox SDK; images of v2.2.0
and earlier do not. Instead of `pip install`, you can add `opensandbox` to
`UV_EXTRAS`, in `.env` for `make dev`, `make docker-start` and `make up` or as a
build arg for your own image; the next `uv sync` then keeps the SDK, at the
version in `backend/uv.lock`.
A non-empty `UV_EXTRAS` replaces the extras detected from `config.yaml`, so
list every extra you need, e.g. `UV_EXTRAS=postgres,opensandbox`. The published
images use exactly that.

Then select the provider:

```yaml
sandbox:
  use: deerflow.community.opensandbox:OpenSandboxProvider
  image: python:3.11
  # api_key: $OPEN_SANDBOX_API_KEY
  # domain: localhost:8080
  # protocol: http
  # request_timeout: 30
  # ready_timeout: 30
  # use_server_proxy: false
  # secure_access: false
  # resource: {cpu: "2", memory: 4Gi}          # limits; default 1 CPU / 2Gi
  # resource_requests: {cpu: "1", memory: 2Gi} # requests; default from the server
  # thread_workspace: {size: 2Gi, storage_class: "", claim_prefix: deerflow-ws-}
  # sandbox_timeout: 14400  # remote lifetime; 0 means explicit cleanup only
  # bash_command_timeout: 600  # default command timeout
  # replicas: 3             # active + warm sandboxes per gateway process
  # idle_timeout: 600       # warm seconds before destroy; 0 disables reaping
  # environment:
  #   PYTHONUNBUFFERED: "1"
```

`api_key` and `domain` may be omitted when `OPEN_SANDBOX_API_KEY` and
`OPEN_SANDBOX_DOMAIN` are set. `use_server_proxy` is useful when DeerFlow can
reach the OpenSandbox management service but cannot directly reach sandbox
`execd` endpoints.

Use unquoted `true` or `false` for `use_server_proxy` and `secure_access`.
Omitted and `null` values default to `false`. Quoted booleans and other
non-boolean values cause a provider startup error.

`secure_access: true` creates each sandbox with OpenSandbox
[Secure Access](https://github.com/opensandbox-group/OpenSandbox/blob/main/docs/guides/secure-access.md):
the ingress gateway, and the server proxy, then reject endpoint requests that
lack the sandbox's access token. The server issues the token with the endpoint
and the SDK attaches it to every execd and file request, so no token setting is
needed in DeerFlow. The server must run the Kubernetes runtime with
`[ingress] mode = "gateway"`; the Docker runtime and other ingress modes reject
the create with HTTP 400.

`resource` sets each sandbox's limits and `resource_requests` its requests,
as maps of resource names to Kubernetes quantities. Without `resource`, the
SDK default of 1 CPU and 2Gi applies to every sandbox. Without
`resource_requests`, the server decides the requests. Only Kubernetes runtimes
apply `resource_requests`; Docker ignores them. Kubernetes uses the limit for
any request you omit, and a request must not exceed its limit, including the
SDK default limits when `resource` is unset (a request of 2 CPU without
`resource` fails at sandbox creation). Positive numbers are passed as strings;
blank names or quantities, zero, negative or non-finite numbers, and other
value types cause a provider startup error.

`thread_workspace` keeps a thread's `/mnt/user-data` (workspace, uploads,
outputs) on a PersistentVolumeClaim instead of inside the sandbox pod, so the
files survive a pod replacement (node drain, eviction) and a Gateway restart.
It is off when unset. With `size` set, every sandbox that belongs to a thread
mounts the claim `<claim_prefix><sandbox id>` (default prefix `deerflow-ws-`;
the sandbox id is the 16-hex token of the user and thread), so the next sandbox
of the same user and thread finds the files again and no other user shares
them. OpenSandbox creates the claim when it is missing (`ReadWriteOnce`,
`storage_class` or the cluster default).

- **One holder per claim.** Before it creates a sandbox, the provider
  terminates any earlier sandbox that still mounts the claim (left by a Gateway
  restart) and waits up to `ready_timeout` until it is gone. Like the warm pool,
  this assumes one Gateway process serves a thread at a time.
- **Deletion.** Deleting an upload removes the live sandbox's copy at once; a
  later sandbox drops uploads the Gateway no longer has when it starts.
  Deleting a thread empties its claim first, in the live sandbox or in a
  short-lived one (which deletes a claim it had to create), and fails (the
  thread stays) when that is not possible.
- **Retention.** OpenSandbox never deletes the claims, not even emptied ones:
  plan a job that removes claims no pod has mounted for a while.
- **Direct sandboxes only.** The claim is a per-sandbox volume. OpenSandbox
  rejects per-sandbox volumes for Pool-backed creates (`extensions.poolRef`),
  and pre-warmed Pool pods keep the storage they were created with. Use a
  non-pooled Kubernetes sandbox; a `BatchSandbox` template volume named
  `user-data` is replaced by the claim. Kubernetes runtimes only.

Values in `sandbox.environment` that start with `$` are resolved from the
Gateway process environment once, when `config.yaml` loads; a missing variable
fails the load. The provider injects the resolved values unchanged, so a secret
that itself starts with `$` reaches the sandbox intact.

## Lifecycle and contract

The provider derives a stable local ID from `(user_id, thread_id)`. A released
sandbox enters an in-process warm pool and only the same scope may reclaim it.
Before parking a user/thread-scoped sandbox, the provider copies regular files
from `/mnt/user-data/outputs` to that owner's local thread outputs directory.
This makes generated artifacts available to Gateway previews and downloads after
the turn finishes. Nested paths and binary content are preserved; uploads and
workspace files are not mirrored. The same scope waits for this copy before its
next acquire.

Output synchronization is best effort: failures log a warning and preserve any
previous complete local copy. Each pass processes at most 2,000 files, a 512 KiB
listing and 512 MiB of downloaded content, with a 100 MiB per-file limit. An
oversized listing skips the pass; a failed or oversized download stops the pass
because a partial stream cannot be charged accurately to the remaining budget.
A 120-second
cooperative deadline is checked between files and download chunks; an active SDK
read is bounded by `request_timeout`, so this is not a hard wall-clock limit.
The listing requires `find`, `head`, `base64` and `mktemp` in the remote image.
If `find` reports a traversal error, complete NUL-framed records are still
mirrored with a warning; oversized or incomplete listings and failed pipeline
stages skip the pass.
Remote links are not followed and linked local destinations are rejected.
Mirrored names must also be portable host paths: traversal, backslashes, colons,
Windows reserved components and components ending in a space or dot are skipped
with a warning, including when the Gateway runs on Unix.
The entire accepted listing is checked before any download for names that differ
only by case or Unicode normalization, including directory components and records
beyond the file limit. All outputs under an ambiguous component are skipped, on
every host, so one remote report cannot overwrite another on a case-insensitive
volume. A path that aliases a differently spelled existing local file or directory
is also skipped; previous complete copies are preserved. Unambiguous outputs
continue to be mirrored.
Files deleted remotely are not removed from the local outputs directory.
Non-UTF-8 filename records are skipped individually with a warning and still
count against the file limit. Each release revisits retained outputs, including
unchanged files; equal file size does not prove equal content. Large accumulated
output directories may reach the pass limits before all files are mirrored.

Skill synchronization is required before a new or reclaimed sandbox is exposed
to the run. OpenSandbox stages the enabled skill view under `skills.container_path`;
an explicit Agent policy replaces the four managed directories with its own view,
including an empty view for an empty list. The provider refuses symlinks in the
skills root or its ancestors. Within a package it preserves relative links to
files and directories in the same package, and skips unsafe links and
non-portable path components with a warning.

A pass uploads at most 2,000 files and links, 512 MiB of file content, and
100 MiB per file. Its 120-second deadline is cooperative: it is checked
between operations, and an in-flight SDK file call is bounded separately by
`request_timeout`. The remote image needs `mkdir`, `rm`, `mv`, `rmdir`, `chmod`,
and `ln -sT` for staging and publication. After swapping the four managed
category directories into place, the provider runs `chmod -R -- a-w` on them.
Because OpenSandbox uses the same execution path and runtime user identity for
skill publication and agent `bash` commands (for example, `root` in the default
`python:3.11` image), removing write bits alone is best-effort filesystem
hardening rather than a kernel-enforced read-only boundary: elevated/root
commands or same-UID processes can still bypass it in `bash`, while
`write_file` and `str_replace` enforce the read-only guard at the tool layer.
Unlike output mirroring, a skill sync
failure fails the acquire or turn. A failed upload before publication leaves
an existing sandbox unavailable to tools in the same scope's warm pool, where
normal expiry and eviction still apply. A retry clears the abandoned staging
directory before uploading again. Failure to set up or publish the staged tree
discards the sandbox rather than making an uncertain skill view available.

Create returns only after the SDK readiness check and DeerFlow's
`/mnt/user-data/{workspace,uploads,outputs}` bootstrap succeed. A bootstrap
failure explicitly destroys the newly created remote sandbox.
Each remote has an independent SDK connection transport. Before an operation,
the adapter renews `sandbox_timeout`; commands use `bash_command_timeout` when
the caller supplies no timeout and extend the renewal horizon when necessary.
Operations are serialized per remote so a shorter renewal cannot overwrite the
horizon of an in-flight long command.
Setting `sandbox_timeout: 0` selects explicit-cleanup mode and disables renewal.

The full DeerFlow surface is implemented:

- `execute_command` forwards per-call environment variables and positive
  wall-clock timeouts through `RunCommandOpts`, preserving stdout, stderr, and
  non-zero exit information in DeerFlow's string result. An explicit
  `CommandExecError` with value `context deadline exceeded` and no numeric
  exit code ends with `Error: command timed out` and `Exit Code: 124`, keeping
  any partial output. Transport exceptions and other missing-code errors keep
  their existing error reporting. Numeric exits, including signal termination
  (`-1`), keep their own code: a signal-only event does not identify whether a
  command deadline or another kill caused it. Servers that expose only that
  signal status need additional deadline information before it can safely be
  normalized to 124.
- Text and binary file operations use OpenSandbox's native filesystem API.
  Append is serialized as a read-modify-write because the SDK has no append
  primitive.
- `list_dir`, `glob`, and `grep` use portable `find`/`grep` commands and the
  shared DeerFlow result parsers.
- All paths must be absolute and traversal-free. Artifact downloads are further
  restricted to `/mnt/user-data`.
- Command-path HTTP 404, HTTP 410, unhealthy-session errors, and broken
  transports evict the dead client so the next acquire cold-starts a
  replacement. A file-path 404 remains an ordinary missing-file error.

`reset()` parks active clients for later cleanup; `shutdown()` destroys active
and warm remotes. Cross-process discovery and ownership coordination are not
implemented yet, so each Gateway process has its own warm pool and capacity
accounting.
