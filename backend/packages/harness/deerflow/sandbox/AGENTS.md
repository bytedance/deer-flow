# Sandbox (`deerflow/sandbox/`)

`Sandbox`, `SandboxProvider`, the local provider, the sandbox tools and pieces all
providers share: identity, leases, environment policy and bounded downloads.
Existing remote providers live in `deerflow/community/<provider>/`; some have
guides.

## Verify

```bash
cd backend
python -m pytest tests -q -k "sandbox or local_grep or env_policy"
make test-blocking-io     # provider lookups run on the event loop
```

Changes to shell quoting, encoding or path mapping also need a native Windows
run; portable string assertions do not replace it.

## Paths

- The agent sees `/mnt/user-data/{workspace,uploads,outputs}` and `/mnt/skills`.
  Virtual paths map to host paths only through the provider's mount table. Tool
  code resolves `/mnt/user-data/...` only and leaves skills, ACP workspaces and
  custom mounts virtual, so there is one source of truth per acquire.
- A virtual parent that has no host directory (the default skills root) is searched
  through its mounts only. Falling back to the host parent would expose unrelated
  host files.
- Error messages translate host paths back to virtual paths at the sandbox
  boundary. The model must not see host paths.
- Both `local` and `local:<user>:<thread>` are local sandbox IDs. Use
  `is_local_sandbox()`.

## Identity, leases and shutdown

- **Sandbox identity is `(user_id, thread_id)`.** Remote IDs come from
  `derive_sandbox_scope_token`. Changing its output orphans every running
  container. A lookup miss acquires by user and thread, never by checkpoint ID.
- **Authorization comes first.** Every sandbox-backed tool call passes the
  `sandbox:execute` gate before it reuses a persisted sandbox ID or acquires a new
  one. A restored ID is not proof of permission.
- **Leases.** Cross-instance ownership decides which Gateway may reap a container.
  `SandboxLeaseManager` releases only after the last local user leaves. Async
  release and cancellation use `try_hold` first so a free scope can return
  capacity even when other scopes occupy all serializer workers. On contention,
  `hold_async` keeps the default executor free for acquisition and rollback.
- **`get()` and `get_scoped()` never block.** They run on the event loop and read
  process memory only. Store and network calls belong in the acquire path.
- **Shutdown can be retried.** A provider whose shutdown failed stays registered so
  that the next attempt can finish. Hosts that drain runs first (the Gateway
  lifespan) take shutdown ownership before any provider exists; providers created
  after that skip their own SIGTERM and SIGINT handlers.
- **Cancellation.** Signal the managed shell before you drain a cancelled command,
  and stop only the processes that belong to the lease owner.

## Security

- **Environment.** `build_sandbox_env()` removes inherited credential variables.
  Values from `sandbox.environment` and per-request secrets are added after the
  scrub. Route every new subprocess launch through it. Channel-managed
  credentials belong to the integration that uses them.
- **Network approval** needs a human. Runs with no interactive responder
  (scheduled, webhook, autonomous, subagent) deny automatically. Never show an
  approval card that nobody can answer.
- **Downloads are bounded while reading.** Use `sandbox/download.py`; the smaller
  of the caller limit and the provider limit applies. A size check after the read
  is too late.
- **Skill isolation.** Mount restricted subagents' skills on first use.
  Keep their mounts separate and map user data to the original thread.

## Tools

- Agent shell commands require a separate execution provider. The local provider
  serves workspace file operations.
- Reads open only regular files; a FIFO open would block forever.
  `write_file(append=True)` is the exception.
- Tool execution depends on operational arguments only. The `description`
  argument is a progress label and may be empty.
- Preserve subprocess working directory handling for direct `LocalSandbox`
  calls that use the `cmd.exe` fallback.
- Local writes publish a new file revision atomically and keep symlink targets and
  metadata. Check write access without truncating the file.
- Line endings are data. Full reads return the stored endings, and `str_replace`
  matches the endings of the file. Remote providers split with `split_file_lines`,
  because `splitlines()` also splits on other Unicode separators.
- A failed or incomplete directory traversal is an error. Returning a partial
  listing makes the model believe that files do not exist.
- Search roots decide what counts as noise. `search.ignore_rules_for()` hides
  `*.log`, `logs/` and other data-looking names except in the user's own files;
  an explicit glob wins. The local provider labels a root from its mount table,
  so a host path the tools resolved from `/mnt/user-data/...` counts as user
  data, and a skills mount or other root keeps the repository filter. Remote
  providers label the root with `search.is_user_data_path()` on the path before
  any rewrite, because e2b and Tenki map the prefix under a home directory. A
  search rooted at the virtual prefix therefore treats the whole backing home as
  user data, including a skills root inside it; a search at the home path
  directly keeps the repository filter. `.upload-*.part` files stay hidden in
  both types. A file named as the search root is read at any size; the 1 MB
  bound only skips files a directory walk discovers.
- Same-path write serialization is scoped to `(sandbox.id, path)`. Two isolated
  sandboxes use the same virtual paths and must not contend.

## Adding a provider

New third-party providers ship as independent external packages
(`sandbox: {use: "pkg.mod:Class"}`), not `deerflow/community/`.

In-tree providers use `derive_sandbox_scope_token`, `AcquireSerializer`,
`WarmPoolLifecycleMixin` and the ownership store in
[aio_sandbox](../community/aio_sandbox/AGENTS.md). Scoped command hooks default to
pass-through, so a provider without server-side sessions needs no change.

- **A provider reporting a failed read as text returns `ReadFailureText`
  and sets `marks_read_failures`.** Otherwise `str_replace` refuses an
  unmarked remote `Error: ...` result on it.
