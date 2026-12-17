# BytePlus veFaaS Cloud Sandbox Provider (`deerflow/community/vefaas_sandbox/`)

Runs each DeerFlow thread sandbox on **[BytePlus Function Service (veFaaS) Cloud Sandbox](https://www.byteplus.com/en/product/vefaas?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow)** using the All-in-One Sandbox (`all-in-one-sandbox`) image (see the [veFaaS documentation](https://docs.byteplus.com/en/docs/vefaas/what-is-vefaas?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow)).

- **Control plane**: BytePlus veFaaS OpenAPI (`Version=2024-06-06`, SigV4 HMAC-SHA256) over `httpx` — no extra cloud SDK dependency required.
- **Data plane**: Reuses DeerFlow's `AioSandbox` HTTP client via the Sandbox App's unified access domain (`X-Faas-Instance-Name: <SandboxId>`) or a `{sandbox_id}` URL template.
- **Per-agent skills isolation**: Advertises `supports_agent_skill_isolation = True` and uploads bounded `tar.gz` skill projections into the remote sandbox.
- **Persistent storage**: Supports optional scoped `InstanceTosMountConfig` mounts (bucket prefix derived from `derive_sandbox_scope_token(user_id, thread_id)`) or automatic output mirroring on release.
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
    tos_mount:
      enabled: false
      bucket: $BYTEPLUS_TOS_BUCKET
      prefix: deerflow-user-data
  replicas: 3
  idle_timeout: 600
  ownership:
    type: redis   # required for multi-worker gateways
```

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
