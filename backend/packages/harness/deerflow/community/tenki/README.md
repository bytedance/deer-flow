# Tenki backend

Runs each DeerFlow sandbox as a [Tenki](https://luxor.ai) cloud sandbox — an
isolated microVM created from a stock base image, with no daemon or local
virtualization to manage. A cloud-hosted alternative to the container-based AIO
sandbox and the local-virtualization BoxLite backend.

## Configuration

```yaml
sandbox:
  use: deerflow.community.tenki:TenkiSandboxProvider
  # api_key: $LUXOR_API_KEY  # optional; omit to use SDK environment variables
  # base_url: https://api.luxor.ai  # SDK default
  image: my-base-image      # optional; Tenki account default base image when omitted
  workspace_id: ws_...       # optional; auto-selected if the account has exactly one
  cpu_cores: 2               # optional per-sandbox vCPUs
  memory_mb: 2048            # optional per-sandbox memory
  replicas: 3                # active + warm microVM cap per gateway process (default: 3)
  idle_timeout: 600          # warm microVM idle seconds before terminate; 0 disables
  max_duration: 14400        # Tenki sandbox lifetime in seconds (default: 4h); 0 uses the account default
  sticky: false              # pin the microVM to its host (only matters with pause/resume)
  # home_dir: /custom  # optional; defaults to the guest home on v1 and v2
  environment:               # injected into every command (and as create-time env)
    PYTHONUNBUFFERED: "1"
```

`sticky` also accepts an environment reference such as `sticky: $TENKI_STICKY`.
Boolean strings are case-insensitive: `false`, `0`, `off`, and `no` disable host
pinning; `true`, `1`, `on`, and `yes` enable it. Invalid boolean values are
rejected when the provider loads its configuration. Omitted or `null` values
keep pinning disabled.

Install the optional SDK before selecting this provider:

```bash
pip install "deerflow-harness[tenki]"
```

Instead of `pip install`, you can add `tenki` to `UV_EXTRAS`, in `.env` for
`make dev`, `make docker-start` and `make up` or as a build arg for your own
image; the next `uv sync` then keeps the SDK, at the version in
`backend/uv.lock`.
A non-empty `UV_EXTRAS` replaces the extras detected from `config.yaml`, so
list every extra you need, e.g. `UV_EXTRAS=postgres,tenki`.

The `tenki>=1.15.0` package (which provides the `tenki_sandbox` module) is an optional
DeerFlow harness extra, not part of the default install. Get an API key from
<https://luxor.ai/docs/sandbox/sdk>.

## Design

Tenki's Python SDK is synchronous, so — unlike BoxLite — the adapter calls the
SDK directly with no event-loop bridge. Sandboxes are named deterministically
from `user_id:thread_id`, released into an in-process warm pool after each agent
turn, and reclaimed (after a liveness health check) by the same thread on the
next acquire. A terminal session error evicts the sandbox and the next acquire
rebuilds it; other transport errors surface to the caller (`exec` is never
auto-retried — it is not idempotent, so re-running could double a command's side
effects). Sandboxes are created with `wait=False` and awaited via `wait_ready()`
so a readiness failure still leaves this provider holding the handle to
terminate, and with an explicit `max_duration` so a long-lived thread does not
lose its sandbox to Tenki's default lifetime mid-conversation.

| File | Role |
| --- | --- |
| `provider.py` | `SandboxProvider` lifecycle, warm pool, scope resolution |
| `sandbox.py`  | `Sandbox` adapter; `execute_command` + file ops |

## Contract coverage

The full `Sandbox` surface is implemented. File transport uses Tenki's native `sandbox.fs`
API; directory and content search shell out and reuse `deerflow.sandbox.search`,
mirroring `e2b_sandbox`:

- `execute_command` — `sh -lc`, with per-call env and timeout.
  Timed-out commands preserve partial output and report `Error: command timed out`
  with `Exit Code: 124`, even if the SDK returned exit code zero. They are not
  retried, and the sandbox remains available for subsequent commands.
- `read_file` / `write_file` / `update_file` — native `fs.read_text` / `fs.mkdir` / `fs.write_stream` (binary-safe, streamed).
- `download_file` — native `fs.read_stream`, restricted to the `/mnt/user-data` prefix; the 100 MB cap is enforced on bytes actually received, so a file growing mid-transfer cannot slip past it.
- `list_dir` / `glob` / `grep` — `find` / `grep` with busybox-portable flags (the fs API is single-level and has no content search); results filtered/capped in Python and reported back under `/mnt/user-data`.

The SDK reads `LUXOR_AUTH_TOKEN` or `LUXOR_API_KEY` and still accepts
`TENKI_AUTH_TOKEN` and `TENKI_API_KEY`. Leave `home_dir` unset to use
`/home/tenki` on v1 or `/home/sandbox` on v2. Both images have a root-owned `/mnt`, so
DeerFlow's `/mnt/user-data` virtual prefix is remapped under the writable
`home_dir` (like `e2b_sandbox`). The provider also best-effort `sudo`-symlinks
`/mnt/user-data` → `home_dir` at create time so agent shell commands using the
literal `/mnt/...` path still work; if `sudo` is unavailable the file APIs keep
working via the remap.

Warm-pool capacity is governed by `sandbox.replicas` across active + warm
sandboxes. `sandbox.idle_timeout` controls how long released warm sandboxes stay
running; `0` disables idle reaping. Active sandboxes are never evicted to satisfy
the cap. Handles awaiting a failed termination also count toward capacity and
cannot be reused. Idle sweeps retry their termination; with idle reaping disabled,
call `shutdown()` again to retry cleanup.

`reset()` retires the provider and parks its existing sandboxes; `shutdown()`
permanently fences admission and requests termination. A synchronous SDK creation
already in progress remains owned by its worker, which requests termination
instead of publishing its late result. Shutdown raises an actionable `RuntimeError`
while acquires or terminations remain outstanding; retry after the workers finish
or the service recovers. An async caller cancelling its wait does not stop the
SDK worker. If the provider remains open, the completed acquire can still be reused
by the same scope. Accepted termination requests do not prove that a remote VM
has physically stopped. Pending handles are process-local and do not survive a
Gateway crash; cross-process orphan recovery remains outside this contract.
The process-exit hook logs outstanding cleanup without an exception traceback;
explicit `shutdown()` calls still raise so callers can retry.

The warm-pool health probe accepts an exact `ok` line alongside login-shell
profile output or stderr warnings. Timeout, nonzero-exit, and command-error
diagnostics still prevent reuse. Failed probes log the sandbox ID and returned
output before the unhealthy microVM is terminated and replaced.

Terminal failures are bound to the adapter that issued the operation. If another
operation already replaced that sandbox, a delayed failure from the old adapter
cannot terminate its healthy replacement, whether active or waiting in the warm pool.

## Scope: stable features only

Only the stable Tenki surface is used — sandbox create/terminate plus
exec/shell/filesystem over shell commands. Volumes, snapshots, and template
builds are intentionally **not** used, so no prebaked image or unstable Tenki
feature is required and any stock base image works.

Not yet implemented (follow-ups): cross-process orphan reconciliation (adopting
sandboxes left by a previous gateway process) and a preview-URL surface.

## Status

Verified end-to-end against live Tenki sandboxes: provider resolution →
`execute_command` → full file-op surface (`read`/`write`/`update`/`download`,
`list_dir`/`glob`/`grep`) → warm-pool reclaim → terminate, plus the
`/mnt/user-data` sudo symlink. Unit tests run in CI without `tenki`
installed; `test_integration_real_sandbox` exercises a real microVM when
`TENKI_API_KEY` is set.
