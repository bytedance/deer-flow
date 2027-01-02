# BytePlus veFaaS Cloud Sandbox Provider (`deerflow/community/vefaas_sandbox/`)

Runs each DeerFlow thread sandbox on **[BytePlus Function Service (veFaaS) Cloud Sandbox](https://www.byteplus.com/en/product/vefaas?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow)** using the All-in-One Sandbox (`all-in-one-sandbox`) image (see the [veFaaS documentation](https://docs.byteplus.com/en/docs/vefaas/what-is-vefaas?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow)).

- **Control plane**: BytePlus veFaaS OpenAPI (`Version=2024-06-06`, SigV4 HMAC-SHA256) over `httpx` — no extra cloud SDK dependency required.
- **Data plane**: Reuses DeerFlow's `AioSandbox` HTTP client via the Sandbox App's unified access domain (`X-Faas-Instance-Name: <SandboxId>`) or a `{sandbox_id}` URL template.
- **Lifecycle modes**: Supports `lifecycle: "thread"` (default warm-pool reuse across turns) and `lifecycle: "request"` (opt-in per-run ephemeral sandboxes destroyed on `release()`, with zero idle warm-pool cost).
- **Per-agent skills isolation**: Advertises `supports_agent_skill_isolation = True` and uploads bounded `tar.gz` skill projections into the remote sandbox.
- **Persistent storage & release sync**: Supports optional scoped `InstanceTosMountConfig` mounts (bucket prefix derived from `derive_sandbox_scope_token(user_id, thread_id)`) or host-backed restoration and release synchronization of `outputs/` and (when `sync_workspace_on_release: true`) `workspace/`.
- **Quarantine fencing & scoped deletion**: Fences unconfirmed teardowns, deferred snapshot teardowns, unknown-outcome creates, and unsynchronized request releases via `VeFaaSWriterFencedError` (optionally journaled to `quarantine_state_path`) and supports strict ordered unit erasure via `delete_scoped_unit()`.
- **Snapshots, pause/resume & image precache** (opt-in): Supports booting from a base `snapshot_id`, pausing idle sandboxes (`pause_on_idle` / `auto_pause`) with automatic `ResumeSandbox` discovery, creating/restoring thread-scoped snapshots on idle (`snapshot_on_idle`) with retention pruning, and asynchronous image precaching (`precache_images` / `precache_on_startup`).
- **Speculative prewarm**: Supports `sandbox.prewarm: true` (and `prewarm_max_concurrent`) to overlap veFaaS sandbox creation and readiness polling with the first model turn on shared-view runs.

If shutdown overlaps an output mirror, it reports incomplete cleanup and keeps
the sandbox available for the copy. Retry shutdown after release finishes.

Uploaded skills are locked with `chmod -R -- a-w`, which is best-effort against
`bash` under the shared `AioSandbox` container identity (often `root`); hard
blocking is enforced by the `write_file`/`str_replace` tool guard.

## Configuration

```yaml
sandbox:
  use: deerflow.community.vefaas_sandbox:VeFaaSSandboxProvider
  # Optional image/port overrides (sandbox.port is required whenever image or vefaas.command is set)
  # image: enterprise-public-ap-southeast-1.cr.volces.com/vefaas-public/all-in-one-sandbox:1.11.0
  # port: 8080
  vefaas:
    region: ap-southeast-1
    endpoint: https://vefaas.ap-southeast-1.byteplusapi.com
    function_id: $BYTEPLUS_VEFAAS_SANDBOX_APP_ID
    sandbox_base_url: $BYTEPLUS_VEFAAS_SANDBOX_BASE_URL
    access_key_env: BYTEPLUS_ACCESS_KEY_ID
    secret_key_env: BYTEPLUS_SECRET_ACCESS_KEY
    cpu_milli: 1000
    memory_mb: 2048
    timeout_minutes: 60
    # Optional container startup command override for image-based creation (requires sandbox.port; ignored when restoring from a snapshot)
    # command: 'sh -c "mkdir -p /mnt/user-data/workspace /mnt/user-data/uploads /mnt/user-data/outputs /mnt/skills && chown -R 1000:1000 /mnt/user-data /mnt/skills && exec /opt/gem/run.sh"'
    # Optional fast-resume, snapshot & image precache settings (all disabled by default)
    # snapshot_id: snap-base-123
    # pause_on_idle: false
    # auto_pause: false
    # snapshot_on_idle: false
    # snapshot_type: disk              # disk | full
    # snapshot_retention_days: 7       # 1..365
    # max_snapshots_per_sandbox: 3     # 1..100
    # precache_images:
    #   - cr-ap-southeast-1.cr.bytepluses.com/namespace/all-in-one-sandbox:latest
    # precache_on_startup: false
    # Optional lifecycle & quarantine fencing settings
    # lifecycle: thread                  # thread (default warm pool) | request (per-run ephemeral)
    # sync_workspace_on_release: false   # defaults to true when lifecycle: request, false when lifecycle: thread
    # quarantine_state_path: /var/lib/deerflow/vefaas-quarantine.json
    tos_mount:
      enabled: false
      bucket: $BYTEPLUS_TOS_BUCKET
      prefix: deerflow-user-data
  replicas: 3
  idle_timeout: 600
  ownership:
    type: redis   # required for multi-worker gateways
```

## Lifecycle Modes (`thread` vs `request`), Persistence & Recovery

### Selecting `thread` vs `request`

| Option / Behavior | `lifecycle: "thread"` (default) | `lifecycle: "request"` (opt-in) |
| --- | --- | --- |
| Instance lifetime | Kept in an in-memory warm pool up to `replicas` and reaped after `idle_timeout` | Provisioned per run with fast readiness backoff and destroyed immediately on `release()` |
| Cross-worker behavior | Discovers live/paused instances via `ListSandboxes` and hands off leases with `take()` | Acquires an exclusive scope claim (`claim()`) before `CreateSandbox`; concurrent writers on the same scope raise `VeFaaSWriterFencedError` |
| `sync_workspace_on_release` default | `false` (`outputs/` mirrored on release; live container retains `/mnt/user-data/workspace` while warm/paused) | `true` (synchronizes both `outputs/` and `workspace/` back to host before destroying the remote sandbox) |
| Idle pause / warm reaper | Supports `pause_on_idle`, `auto_pause`, `snapshot_on_idle`, and `replicas` eviction | Skips warm-pool discovery, idle reaper thread, and soft `replicas` cap (`pause_on_idle` is ignored; `snapshot_id` / `snapshot_on_idle` restore still applies on create) |

Use `lifecycle: "thread"` for interactive multi-turn chat sessions where warm reuse minimizes per-turn latency. Use `lifecycle: "request"` for long-lived or sporadic bot/automation workloads that require zero idle compute cost between runs.

### Release & Persistence Semantics (Host Sync vs TOS)

1. **Host-backed persistence (`tos_mount.enabled: false`, default)**:
   - **On acquire**: Restores host `workspace/`, `uploads/`, and `outputs/` (packing `workspace/` first) into `/mnt/user-data` via a bounded `tar.gz` upload (`<= 5,000` files, `<= 64 MiB`, preserving POSIX permissions with `tar -xzpf`). In `lifecycle: "request"`, host `workspace/` is authoritative over a snapshot's `workspace/` and replaces it on restore even when `/tmp/.deerflow-vefaas-initialized` is present.
   - **On release**:
     - Mirrors `/mnt/user-data/outputs` additively to the host thread `outputs/` directory (skipping case- or Unicode-normalization-ambiguous paths across the full listing).
     - When `sync_workspace_on_release: true` (the default in `lifecycle: "request"`), stages all regular files from `/mnt/user-data/workspace` (`<= 2,000` files, `<= 512 MiB`, `<= 512 KiB` listing), preserves POSIX file modes (including executable bits), and — **only after a verified complete workspace restore, complete listing, safe path validation, and error-free download** — removes stale host workspace files/empty directories (propagating `rm` and `mv` across requests) before committing the staged files.
     - **Failure preservation in `request` mode**: If listing, path validation, or transferring `outputs/` or `workspace/` fails, hits a transfer cap/deadline, or cannot run because the sandbox is dirty during `release()` in `lifecycle: "request"`, the provider **does not** call `KillSandbox`. Instead, it retains the live sandbox handle in pending sync state, journals the remote ID under `unsynced_remote_ids` in `quarantine_state_path`, fences the scope, and raises `VeFaaSWriterFencedError`. Retrying `provider.release(sandbox_id)` or invoking the next `provider.acquire(...)` retries synchronization first and destroys the remote sandbox only after persistence succeeds (or clears the entry automatically if `DescribeSandbox` confirms the remote instance is already absent).
2. **Scoped TOS mount (`tos_mount.enabled: true` at `local_mount_path: /mnt/user-data`)**:
   - Mounts `s3://{bucket}/{prefix}/{sandbox_id}` (or `s3://{bucket}/{sandbox_id}` when `prefix` is empty, where `sandbox_id = derive_sandbox_scope_token(user_id, thread_id)`) directly at `/mnt/user-data`.
   - Host upload restoration and release mirroring of `workspace/` and `outputs/` are skipped because user data lives directly in TOS.
   - Multi-worker gateways mounting writable TOS prefixes **must** configure `sandbox.ownership.type: redis` so exclusive scope claims and snapshot fences prevent two sandboxes from mounting the same prefix concurrently.

### Example `request` Lifecycle Configuration

```yaml
sandbox:
  use: deerflow.community.vefaas_sandbox:VeFaaSSandboxProvider
  vefaas:
    region: ap-southeast-1
    function_id: $BYTEPLUS_VEFAAS_SANDBOX_APP_ID
    sandbox_base_url: $BYTEPLUS_VEFAAS_SANDBOX_BASE_URL
    access_key_env: BYTEPLUS_ACCESS_KEY_ID
    secret_key_env: BYTEPLUS_SECRET_ACCESS_KEY
    lifecycle: request
    # Defaults to true when lifecycle: request (ignored when /mnt/user-data is TOS-mounted)
    sync_workspace_on_release: true
    # Per-worker local journal (mode 0600) persisting quarantine fences across process restarts
    quarantine_state_path: /var/lib/deerflow/worker-1/vefaas-quarantine.json
    tos_mount:
      enabled: false
      bucket: $BYTEPLUS_TOS_BUCKET
      prefix: deerflow-bots
  ownership:
    type: redis   # required whenever multiple gateway workers share a veFaaS Sandbox App
```

### Quarantine State File Constraints & Supported Recovery

- **`quarantine_state_path` deployment constraints**:
  - Persists quarantined remote sandbox IDs (`remote_ids`), unsynchronized request-mode remote sandbox IDs (`unsynced_remote_ids`), and unknown-outcome `CreateSandbox` scope fences (`scopes`) atomically (`0600` temp file + `fsync` + `replace`).
  - Must point to a **worker-local persistent filesystem path** (one file per worker process/pod on durable local/PVC storage). Do not share a single `quarantine_state_path` file across concurrent OS processes or NFS mounts; cross-worker exclusion is coordinated through `sandbox.ownership` (`redis`).
  - Startup fails closed (`RuntimeError`) if an existing `quarantine_state_path` is unreadable, corrupt, or has an unsupported schema version.
- **When `VeFaaSWriterFencedError` is raised & how recovery works**:
  - **Unsynchronized request release (`unsynced_remote_ids`)**: After a restart with `quarantine_state_path`, `acquire()` will **never** auto-`KillSandbox` a persisted `unsynced` remote instance; it stays fenced until `DescribeSandbox` confirms absence or an operator confirms absence externally and calls `provider.release_quarantine(sandbox_id, confirm_absent=True)` (which also clears pending sync state and persisted `unsynced_remote_ids`). During `shutdown()`, per-sandbox sync/teardown failures are collected so all remaining active sandboxes are still torn down before reporting incomplete shutdown.
  - **Unconfirmed teardown or deferred snapshot teardown**: If `KillSandbox` fails, `DescribeSandbox` has not yet confirmed absence/terminal failure, or an asynchronous `create_snapshot(wait=False)` holds an active snapshot fence on the retiring generation, the remote ID stays quarantined and blocks replacement. On the next `acquire()`, once any active snapshot settles, the provider automatically retries `KillSandbox` + `DescribeSandbox` and clears quarantine upon authoritative absence proof.
  - **Uncertain `CreateSandbox` outcome**: Transport timeouts, `408`/`5xx` responses, and malformed/truncated `2xx` responses that cannot establish the remote `SandboxId` fence the logical scope (`scopes` in `quarantine_state_path`) and retain the shared cross-worker ownership claim until reconciled. Subsequent `acquire()` calls query `ListSandboxes`; if a matching remote instance materialized, the provider kills it, confirms absence via `DescribeSandbox`, and clears the fence automatically. Because an empty `ListSandboxes` response cannot prove an eventual create will never materialize, an empty scope remains fenced across workers until an operator confirms absence externally and calls `provider.release_quarantine(sandbox_id, confirm_absent=True)`.
  - **Verifiable unit erasure (`delete_scoped_unit`)**: Calling `provider.delete_scoped_unit(sandbox_id, revoke_key=..., purge_storage=...)` (or `provider.delete_thread_storage(thread_id, user_id=...)`) holds and renews a destructive ownership claim across the entire flow (sandbox kill, snapshot listing/deletion, and `purge_storage`), verifies claim ownership immediately before calling `purge_storage(storage_prefix)`, discovers all matching remote instances, refuses without killing if any output mirror or `snapshot-fence:<remote_id>` is active, detaches local handles before closing them, kills and confirms absence of every remote generation, deletes metadata-verified snapshots, and invokes `purge_storage(storage_prefix)` only after all preceding steps succeed.

### Non-Root `all-in-one-sandbox` Images (`command`)

Newer `all-in-one-sandbox` images (such as `1.11.0`) run `/v1/shell/exec` as non-root `uid=1000` (`gem`). Set `sandbox.vefaas.command` together with `sandbox.port` (for example `8080`, since veFaaS `CreateSandbox` requires `InstanceImageInfo.Port` whenever `InstanceImageInfo` is supplied) to prepare and `chown` `/mnt/user-data` and `/mnt/skills` before `exec /opt/gem/run.sh` so bootstrap, uploads, and skill sync succeed.

This startup command override applies only to **image-based** sandbox creation. Whenever `CreateSandbox` restores from a `SnapshotId` (via `snapshot_id` or `snapshot_on_idle`), veFaaS inherits the startup command from the snapshot and ignores the request's `InstanceImageInfo.Command`; operators using snapshots must capture a snapshot from a sandbox booted with the corrected startup command.

## Snapshot Retention & Cleanup

- When `snapshot_on_idle: true` is enabled, idle snapshots retain the thread's workspace filesystem. Restoring from a snapshot preserves the snapshot's workspace/outputs while still refreshing `/mnt/skills` and syncing host `uploads/` when `/tmp/.deerflow-vefaas-initialized` is already present.
- Set `snapshot_retention_days` (e.g. `7`) alongside `max_snapshots_per_sandbox` (default `3`) in multi-tenant deployments so veFaaS automatically expires snapshots for inactive threads; when `snapshot_retention_days` is omitted, veFaaS applies the platform default retention policy.
- DeerFlow's `SandboxProvider` interface does not currently expose a thread-deletion hook. To delete a thread's snapshots on demand (for example, on user/thread erasure), derive `sandbox_id = derive_sandbox_scope_token(user_id=..., thread_id=...)` and call `provider.delete_snapshot(snap.id)` for each record returned by `provider.list_snapshots(sandbox_id)`.

## Verification

```bash
cd backend
uv run pytest tests/test_vefaas_sandbox_provider.py -q
uv run pytest tests/blocking_io/test_vefaas_sandbox.py -q
```
