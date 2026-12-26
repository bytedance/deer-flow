# DeerFlow Sandbox Provisioner

The **Sandbox Provisioner** is a FastAPI service that dynamically manages sandbox Pods in Kubernetes. It provides a REST API for the DeerFlow backend to create, monitor, and destroy isolated sandbox environments for code execution.

## Architecture

```
┌────────────┐  HTTP  ┌─────────────┐  K8s API  ┌──────────────┐
│  Backend   │ ─────▸ │ Provisioner │ ────────▸ │  Host K8s    │
│  (gateway/ │        │   :8002     │           │  API Server  │
│ langgraph) │        └─────────────┘           └──────┬───────┘
└────────────┘                                          │ creates
                                                        │
                          ┌─────────────┐         ┌────▼─────┐
                          │   Backend   │ ──────▸ │  Sandbox │
                          │ (NodePort   │ or DNS  │  Pod(s)  │
                          │  /ClusterIP)│         └──────────┘
                          └─────────────┘
```

### How It Works

1. **Backend Request**: When the backend needs to execute code, it sends a `POST /api/sandboxes` request with a `sandbox_id`, `thread_id`, optional `user_id`, and the configured `skills_container_path` (default: `/mnt/skills`).

2. **Pod Creation**: The provisioner creates a dedicated Pod in the `deer-flow` namespace with:
   - The sandbox container image (all-in-one-sandbox)
   - HostPath volumes mounted for:
     - `{skills_container_path}/{public,custom,legacy}` → Default read-only skill projections
     - `{skills_container_path}/integrations` → Optional read-only managed-integration projection supplied by the Gateway
     - `/mnt/user-data` → Read-write access to thread-specific data
   - Resource limits (CPU, memory, ephemeral storage)
   - Readiness/liveness probes

3. **Service Creation**: A Service is created to expose the Pod. By default this is a NodePort Service for Docker Compose compatibility. Set `SANDBOX_SERVICE_TYPE=ClusterIP` when the backend runs inside the Kubernetes cluster.

4. **Access URL**: In NodePort mode, the provisioner returns `http://{NODE_HOST}:{NodePort}`. In ClusterIP mode, it returns a Kubernetes service DNS URL like `http://sandbox-{sandbox_id}-svc.{namespace}.svc.cluster.local:8080`.

5. **Cleanup**: When the session ends, `DELETE /api/sandboxes/{sandbox_id}` removes both the Pod and Service.

The sandbox business endpoints are implemented as synchronous FastAPI handlers
because the Kubernetes Python client used here is synchronous. Starlette runs
sync handlers in its worker pool, keeping create/read/list/delete K8s API calls
and service access polling off the ASGI event-loop thread. Keep `/health`
lightweight; do not move the sandbox CRUD handlers back to `async def` unless
the K8s client path is also made async or explicitly offloaded.

## Requirements

Host machine with a running Kubernetes cluster (Docker Desktop K8s, OrbStack, minikube, kind, etc.)

Upgrade the provisioner before the Gateway. A provisioner rollback that removes
the cold-adoption fields makes new Gateways defer cold acquisition until the
compatible provisioner is restored. Cold discovery requires no additional RBAC
permissions.

### Enable Kubernetes in Docker Desktop
1. Open Docker Desktop settings
2. Go to "Kubernetes" tab
3. Check "Enable Kubernetes"
4. Click "Apply & Restart"

### Enable Kubernetes in OrbStack
1. Open OrbStack settings
2. Go to "Kubernetes" tab
3. Check "Enable Kubernetes"

## API Endpoints

Every `/api/*` endpoint requires an `X-API-Key` header that matches
`PROVISIONER_API_KEY`. Without a match it answers `401`, and while
`PROVISIONER_API_KEY` is empty it answers `401` to every request. `/health`
needs no key.

### `GET /health`
Health check endpoint.

**Response**:
```json
{
  "status": "ok"
}
```

### `POST /api/sandboxes`
Create a new sandbox Pod + Service.

**Request**:
```json
{
  "sandbox_id": "abc-123",
  "thread_id": "thread-456",
  "user_id": "user-789"
}
```

`user_id` is optional for backwards compatibility and defaults to `default`. When `USERDATA_PVC_NAME` is set, the provisioner uses it to isolate PVC-backed user-data directories.

Create responses include the same observed readiness and binding fields as
single-sandbox status responses. A new Service carries the UID returned by this
request's successful Pod creation. An AlreadyExists response, a retained Service
or a same-name replacement can leave that proof missing or stale. POST preserves
existing Service annotations and reports an unverified binding as null. Pod
adoption marks and creation rollback protections retain their existing behavior.

When the Gateway mounts that same storage at its DeerFlow home and the PVC
subpaths align, set `sandbox.thread_data_mounts: true` in the Gateway's
`config.yaml` to skip redundant upload-time sandbox acquire/sync. Leave the
field unset when using unrelated storage or when the mount relationship is
uncertain.

**Response**:
```json
{
  "sandbox_id": "abc-123",
  "sandbox_url": "http://host.docker.internal:32123",
  "status": "Pending"
}
```

**Idempotent**: Calling with the same `sandbox_id` returns the existing sandbox info.

### `GET /api/sandboxes/{sandbox_id}`
Get status and URL of a specific sandbox.

**Response**:
```json
{
  "sandbox_id": "abc-123",
  "sandbox_url": "http://host.docker.internal:32123",
  "status": "Running",
  "container_id": "pod-uid-a",
  "service_pod_uid": "pod-uid-a",
  "pod_ready": true,
  "sandbox_crash_looping": false
}
```

A Pod with a deletion timestamp reports `Terminating`. For `pod_ready` to be
true, the Pod must be Running with a true Ready condition and a ready
`sandbox` container outside a crash loop. The Service must select this
sandbox, match the observed Pod's labels and carry its matching creation-time
`deer-flow/pod-uid` annotation for cold adoption. Both single-sandbox GET and
list requests are read-only. URL and binding come from one Service snapshot,
and readiness and Pod identity come from one Pod snapshot. An unverified binding
is reported as null. Status reads never derive or overwrite a binding from a
current Pod observation.

For new and repeated creates, the provisioner uses the first usable Service
snapshot for both the URL and binding. Once it has that snapshot, only a Pod
lookup returning 404 can send a repeated create down the creation path.
New creates retry transient Service reads within the URL wait.

Missing response fields require a provisioner-first upgrade. Missing or stale
creation proof requires operator-coordinated draining and replacement of the
affected Pod and Service, respecting active users and ownership leases. Retrying
status reads leaves that proof unchanged and can continue to defer cold
acquisition. Uncertainty does not authorize creation or deletion.
Pod Ready remains required
even when the sandbox container alone is ready, including while a broker sidecar
is starting. The full cold-admission gate does not cover Gateway warm-pool
reclaim or startup batch adoption.

A 404 can mean the Service has no usable URL or the Pod is gone.
`GET /api/sandboxes/{sandbox_id}/presence` checks the Pod independently.
Only a confirmed absence allows a cold caller to create a new Pod.

### `DELETE /api/sandboxes/{sandbox_id}`
Destroy a sandbox Pod + Service.

**Response**:
```json
{
  "ok": true,
  "sandbox_id": "abc-123"
}
```

### `GET /api/sandboxes`
List all sandboxes currently managed.

The listing returns HTTP 500 instead of a partial one, so the Gateway never
reads an incomplete enumeration as a complete one:

- A Service with no `sandbox-id` label, or with no usable endpoint. The listing
  selects Services by the `app=deer-flow-sandbox` label and requires a
  `sandbox-id` label; it builds each URL from the `http` NodePort mapping;
  ClusterIP mode uses the Service DNS name (see
  [Running several replicas](#running-several-replicas)).
- A Pod that cannot be read or whose capacity metadata is invalid. Fix or
  delete the offending sandbox.

A 404 for the Pod is skipped because its Service can outlive it. A failure
answers with the free-form `detail` for a human and, next to it, a known
`error_code` and the `sandbox_id` when one is known:

```json
{
  "detail": "Failed to inspect sandbox abc-123: HTTP 503",
  "error_code": "pod_inspect_failed",
  "sandbox_id": "abc-123"
}
```

`error_code` is one of `service_list_failed`, `service_missing_sandbox_id`,
`service_without_endpoint`, `pod_inspect_failed`, or `pod_metadata_invalid`.
The Gateway reports only the known `error_code`, the validated `sandbox_id` and
the HTTP status; it does not copy `detail`, because a proxy in front of the
provisioner can rewrite the body to echo request headers. The `sandbox_id` is
read from that same body, so the Gateway scrubs its configured API key out of
the value before reporting it.

A Gateway older than these fields ignores them and reports the failure the way
it did before. A Gateway newer than a provisioner that does not send them
reports the HTTP status alone. Either way the reason stays in the provisioner's
own log. Upgrade the provisioner before the Gateway: an older provisioner can
still answer HTTP 200 with a partial list, which the Gateway cannot tell from a
complete enumeration.

**Response**:
```json
{
  "sandboxes": [
    {
      "sandbox_id": "abc-123",
      "sandbox_url": "http://host.docker.internal:32123",
      "status": "Running"
    }
  ],
  "count": 1
}
```

The Gateway requires `count` to be present and to equal the number of returned
entries; a missing or mismatched count fails the enumeration.

## Configuration

When `USERDATA_PVC_NAME` is set, user-data and extra mounts share the `user-data` volume.
User data, extra mounts and Lark broker credentials use separate `subPath` mounts
on that volume. Read-only flags remain per mount; broker credentials are mounted
only in the broker container. This avoids repeated claim publication on NFS CSI
drivers that cannot handle multiple volume declarations for one claim. Without
`USERDATA_PVC_NAME`, each hostPath keeps its own volume.

If you use the optional prepopulated `SKILLS_PVC_NAME` fallback, give it a different
claim from `USERDATA_PVC_NAME`. Pods that use the fallback declare a separate
`skills` volume, and CSI drivers can reject two declarations of the same claim.

The provisioner is configured via environment variables (set in [docker-compose-dev.yaml](../docker-compose-dev.yaml)):

| Variable | Default | Description |
|----------|---------|-------------|
| `PROVISIONER_API_KEY` | empty | **Required.** The key the Gateway sends as `X-API-Key`. While it is empty, every `/api/*` request answers `401`. Set it in the root `.env` (generate one with `openssl rand -hex 32`); Compose passes it to the provisioner and the Gateway, and `config.yaml` sends it with `sandbox.provisioner_api_key: $PROVISIONER_API_KEY` |
| `K8S_NAMESPACE` | `deer-flow` | Kubernetes namespace for sandbox resources |
| `SANDBOX_IMAGE` | `enterprise-public-cn-beijing.cr.volces.com/vefaas-public/all-in-one-sandbox:latest` | AIO-compatible container image for sandbox Pods |
| `SANDBOX_CONTAINER_PORT` | `8080` | Sandbox container port the image listens on. Values below 1024 add the safe `net.ipv4.ip_unprivileged_port_start=0` Pod sysctl, which the cluster must allow (kubelet safe list since Kubernetes 1.22; kernel 4.11+), because the container drops `NET_BIND_SERVICE` |
| `SANDBOX_READINESS_INITIAL_DELAY_SECONDS` | `5` | Seconds before the first [sandbox readiness check](../../docs/guide/sandbox.md#kubernetes-sandbox-readiness) (minimum 0) |
| `SANDBOX_READINESS_PERIOD_SECONDS` | `5` | Seconds between sandbox readiness checks (minimum 1) |
| `LARK_CLI_INIT_IMAGE` | empty (feature off) | Optional lark-cli init image (Pattern A). When set, sandbox Pods requesting the lark-cli runtime get an init container + shared `emptyDir` that provisions `lark-cli`, instead of a hostPath/PVC runtime mount. See [`docker/lark-cli-init`](../lark-cli-init/README.md) |
| `LARK_CLI_BROKER_IMAGE` | empty (feature off) | Optional lark-cli broker image (Pattern B, issue #4338). When set, sandbox Pods requesting the broker get a shim init container + a `lark-cli-broker` sidecar that holds the credentials; the plaintext `config`/`data` are mounted into the **sidecar only**, never the sandbox. Supersedes `LARK_CLI_INIT_IMAGE` when both are set. See [`docker/lark-cli-broker`](../lark-cli-broker/README.md) |
| `THREADS_HOST_PATH` | - | **Host machine** path to threads data directory (must be absolute) |
| `DEER_FLOW_HOST_BASE_DIR` | `/.deer-flow` | **Host machine** DeerFlow data root containing global and per-user `skills_view` projections |
| `SKILLS_PVC_NAME` | empty (use hostPath) | PVC name for skills volume; when set, sandbox Pods use PVC instead of hostPath |
| `SKILLS_PVC_SUBPATH_TEMPLATE` | empty | Optional `subPath` template for `SKILLS_PVC_NAME`. Supports `{user_id}` and `{thread_id}`. When empty, the skills PVC root is mounted unchanged. The template is validated at startup even when `SKILLS_PVC_NAME` is empty: other placeholders, non-empty format specs or conversions, and rendered subPaths that are absolute, contain a `..` path segment, or contain literal braces are rejected |
| `USERDATA_PVC_NAME` | empty (use hostPath) | PVC name for user-data volume; when set, uses PVC with `subPath: deer-flow/users/{user_id}/threads/{thread_id}/user-data` |
| `KUBECONFIG_PATH` | `/root/.kube/config` | Path to kubeconfig **inside** the provisioner container. If the default file is absent and in-cluster configuration loads successfully, startup skips the 30-second wait. Set this variable explicitly (even to the default path) to wait for a delayed mount before falling back to in-cluster configuration. |
| `SANDBOX_SERVICE_TYPE` | `NodePort` | Service type for sandbox access. Use `ClusterIP` when backend and provisioner run inside the same Kubernetes cluster |
| `NODE_HOST` | `host.docker.internal` | Hostname that backend containers use to reach host NodePorts; ignored when `SANDBOX_SERVICE_TYPE=ClusterIP` |
| `K8S_API_SERVER` | (from kubeconfig) | Override K8s API server URL (e.g., `https://host.docker.internal:26443`). Must use `https://` |
| `K8S_API_SERVER_CA_FILE` | (from kubeconfig) | CA bundle used to verify the API server certificate when `K8S_API_SERVER` overrides the address |
| `K8S_API_SERVER_TLS_SERVER_NAME` | kubeconfig `tls-server-name`, else the original kubeconfig host | Certificate name to match after the address rewrite; set it when the certificate does not cover the original kubeconfig host |
| `K8S_API_SERVER_INSECURE` | empty (verification on) | Set to `1` to disable TLS verification for a trusted local cluster. Logs a warning; the URL must still use `https://` |

For the sandbox CPU, memory and ephemeral storage environment variables and their
defaults, see [Kubernetes sandbox Pod resources](../../docs/guide/sandbox.md#kubernetes-sandbox-pod-resources).

For new sandbox requests, the Gateway also sends the effective AIO shell-session
capacity derived from `subagent_runtime.max_running`. The provisioner writes it
to the sandbox Pod as `MAX_SHELL_SESSIONS`; requests from older Gateways omit the
field and retain the image default. Discovery responses report the effective
capacity. The Gateway replaces a lower-capacity Pod through its ownership-fenced
replacement path once the previous owner and recovery grace permit it. A create
request for an existing Pod with insufficient capacity returns HTTP 409; the
provisioner does not delete an existing Pod to upgrade its capacity, including
after a transient Gateway discovery failure. If the old Pod has already gone
but its Service remains, create can safely provision the missing Pod.

The Gateway also forwards the operator's `sandbox.environment` map, and the
provisioner writes those entries to the sandbox container so image-level knobs
such as `DISABLE_JUPYTER=true` or `DISABLE_CODE_SERVER=true` reach Kubernetes
sandboxes the same way they reach local Docker ones. A Gateway that provisions
through this service leaves `AIO_BASH_MAX_SESSIONS`, `MAX_SHELL_SESSIONS` and
`DEERFLOW_LARK_BROKER_URL` out of that map, because it already sends them
through the dedicated fields above; the provisioner ignores those names in the
map if another client sends them anyway, so one Pod keeps a single source per
setting. All 32 entries a request may carry are therefore the operator's own,
keys must match `[A-Za-z_][A-Za-z0-9_]*` within 64 characters, and a value is
limited to 1024 characters. Values are written literally: a `$` is escaped so
Kubernetes does not expand `$(NAME)` or collapse `$$` before the container reads
the value.

The Gateway applies those limits to the filtered map while it starts, so a map
this service would refuse stops the Gateway with `sandbox.environment` named
instead of failing the first sandbox create. Sandbox allocation itself stays
lazy.

Both directions of a version skew drop the profile silently, so upgrade the
provisioner before you rely on it. A request from a Gateway older than this
change carries no map and produces the same Pods as before; a new Gateway
talking to a provisioner from before this change gets a successful create whose
Pod ignores the map. Existing Pods also keep the environment they were created
with until they are recreated.

### Custom sandbox image

Provisioner-created sandbox Pods use the provisioner's `SANDBOX_IMAGE` environment variable. This is separate from `sandbox.image` in `config.yaml`, which applies to local Docker or Apple Container mode.

For persistent dependencies, build an image that extends the default `all-in-one-sandbox` image and set `SANDBOX_IMAGE` to your published tag. A from-scratch image must remain compatible with the AIO sandbox HTTP API consumed by `agent-sandbox`, keep `/mnt/user-data` writable, and listen on the configured sandbox port. Provisioner-created Pods do not mount the default ServiceAccount token, so a custom image must not assume `/var/run/secrets/kubernetes.io/serviceaccount/` exists. The provisioner has no setting for a projected ServiceAccount-token volume, and an image cannot add Pod volumes or mounts; an image that needs in-cluster credentials or the API server CA must obtain them another way, such as including them in the image or receiving them through `sandbox.environment`. The sandbox container also keeps only the five capabilities listed in [Security Considerations](#security-considerations). `SANDBOX_CONTAINER_PORT` (Helm `provisioner.sandboxPort`) may be below 1024; the provisioner then sets the safe `net.ipv4.ip_unprivileged_port_start=0` Pod sysctl, which the cluster must allow (kubelet safe list since Kubernetes 1.22; kernel 4.11+), because the sandbox container drops `NET_BIND_SERVICE`, so every low port is bindable. With a port at or above 1024 the Pod sets no sysctl, so a secondary low port (for example 443 next to an 8080 API) may fail if it falls below the runtime's effective `ip_unprivileged_port_start`: containerd 2.0 defaults that floor to 0 for CRI Pods, while older or differently configured runtimes may leave it at 1024, and the provisioner has no switch for that case. Because the container sets `allowPrivilegeEscalation: false`, the kernel also ignores file capabilities, so a binary that relies on one (for example `cap_net_raw+ep`) cannot be restored through the allowlist. An image that needs another capability requires changing that allowlist in the provisioner.

See [Building a Custom AIO Sandbox Image](../../backend/docs/CONFIGURATION.md#building-a-custom-aio-sandbox-image) for the runtime contract and a minimal Dockerfile example.

### Computer Use desktop manifests

`desktop.py` renders the unprivileged desktop that the Gateway's `remote_cua`
Computer Use backend connects to: a single-replica Deployment, its Service, a
mandatory egress NetworkPolicy that blocks cluster-internal ranges and an
ingress NetworkPolicy that admits only the Gateway. It does not use the
provisioner API: run it once and apply the output. The Helm chart renders the
same objects from `computerUse.desktop`. Read
[Kubernetes desktop template](../../docs/guide/computer-use.md#kubernetes-desktop-template)
for the security model and the Gateway configuration.

```bash
docker exec -e DESKTOP_IMAGE=registry.example.com/my-desktop:1.0 \
  -e DESKTOP_TOKEN_SECRET=deer-flow-desktop-token \
  deer-flow-provisioner python desktop.py > desktop.yaml
kubectl apply --dry-run=server -f desktop.yaml && kubectl apply -f desktop.yaml
```

Validate on the server first: `kubectl apply` keeps going after one object
fails, so a rejected NetworkPolicy would leave the desktop running without
isolation. A Gateway in Docker Compose is outside the cluster, so use
`DESKTOP_SERVICE_TYPE=NodePort` with `DESKTOP_INGRESS_CIDRS` set to the node
addresses, and `base_url: http://<NODE_HOST>:<nodePort>`.

The command prints the matching `computer_use.remote.base_url` on stderr, and
any invalid setting stops it before it prints a manifest. Desktop Pods are
labelled `app=deer-flow-desktop` and never `app=deer-flow-sandbox`, so the
sandbox orphan sweep leaves them alone.

| Variable | Default | Description |
|----------|---------|-------------|
| `DESKTOP_IMAGE` | none | **Required.** The operator-supplied desktop runtime image. DeerFlow ships none and never defaults to an FSL-1.1-MIT image such as `cua-spacesd` |
| `DESKTOP_TOKEN_SECRET` | none | **Required.** Secret that holds the bearer token the Gateway sends as `computer_use.remote.token` |
| `DESKTOP_TOKEN_SECRET_KEY` / `DESKTOP_TOKEN_ENV` | `CUA_ENV_TOKEN` / `CUA_ENV_TOKEN` | Key in that Secret, and the variable the image reads it from |
| `K8S_NAMESPACE` | `deer-flow` | Namespace of every rendered object |
| `DESKTOP_NAME` | `deer-flow-desktop` | Name of the Deployment and Service, and the prefix of the NetworkPolicies |
| `DESKTOP_PORT` | `3211` | Port the image serves MCP-over-HTTP on |
| `DESKTOP_IMAGE_PULL_POLICY` / `DESKTOP_IMAGE_PULL_SECRETS` | `IfNotPresent` / empty | Pull policy and comma-separated pull Secret names |
| `DESKTOP_RUN_AS_USER` / `DESKTOP_RUN_AS_GROUP` / `DESKTOP_FS_GROUP` | `1000` | Non-root ids; `0` is refused |
| `DESKTOP_READ_ONLY_ROOT_FILESYSTEM` | `true` | Set `false` only for an image that cannot run read-only |
| `DESKTOP_WRITABLE_PATHS` | `/tmp,/var/tmp,/run` | Comma-separated paths that each get an `emptyDir`; add the image's HOME |
| `DESKTOP_WRITABLE_SIZE_LIMIT` / `DESKTOP_SHM_SIZE_LIMIT` | `1Gi` / `1Gi` | Size of each writable `emptyDir` and of the memory-backed `/dev/shm` |
| `DESKTOP_{CPU,MEMORY,EPHEMERAL_STORAGE}_{REQUEST,LIMIT}` | `500m`/`2`, `1Gi`/`4Gi`, `1Gi`/`4Gi` | Container requests and limits |
| `DESKTOP_SERVICE_TYPE` | `ClusterIP` | `NodePort` only for a Gateway outside the cluster |
| `DESKTOP_GATEWAY_POD_LABELS` | `app.kubernetes.io/component=gateway` | Labels of the Gateway Pods the ingress policy admits; empty admits only `DESKTOP_INGRESS_CIDRS` |
| `DESKTOP_GATEWAY_NAMESPACE` | empty (same namespace) | Namespace of those Gateway Pods |
| `DESKTOP_INGRESS_CIDRS` | empty | Extra ingress sources, for a Gateway outside the cluster |
| `DESKTOP_EGRESS_BLOCKED_CIDRS` | empty | Destinations blocked on top of the built-in internal ranges, such as the cluster Pod and Service CIDRs |
| `DESKTOP_DNS_NAMESPACE` / `DESKTOP_DNS_POD_LABELS` | `kube-system` / `k8s-app=kube-dns` | The DNS Pods the desktop may query on port 53 |
| `DESKTOP_DNS_CIDRS` | empty | Extra DNS server addresses reachable on port 53 only, such as a NodeLocal DNSCache address |

### Lark CLI sandbox runtime (Pattern A)

Agents run `lark-cli` **inside** the sandbox, so the binary must exist in the
sandbox container. Instead of the Gateway downloading Linux binaries from GitHub
at install time and mounting them via hostPath/PVC, the provisioner can inject
`lark-cli` with an **init container + shared `emptyDir`**:

1. Publish a lark-cli init image (see [`docker/lark-cli-init`](../lark-cli-init/README.md))
   and set `LARK_CLI_INIT_IMAGE` on the provisioner.
2. When a sandbox is created with `provision_lark_cli_runtime: true` (the Gateway
   sends this automatically once the managed Lark skill pack is installed), the
   Pod gets a `lark-cli-runtime` `emptyDir`, an `lark-cli-init` init container
   that copies the runtime into it, and a read-only runtime mount on the sandbox
   container at `/mnt/integrations/lark-cli/runtime`. Any hostPath/PVC extra
   mount at that path is dropped (the init container supersedes it); the per-user
   `config`/`data` credential mounts are unchanged.

`GET /api/capabilities` returns `{"lark_cli_init_image": true|false}` so the
Gateway can surface a sandbox-runtime readiness signal in
`/api/integrations/lark/status` — a green UI can't then hide a chat-time
`lark-cli: command not found`.


### PVC User-Data Upgrade Note

Older provisioner versions mounted PVC user-data from `threads/{thread_id}/user-data`. The user-scoped layout mounts from `deer-flow/users/{user_id}/threads/{thread_id}/user-data`.

If an existing deployment already has PVC-backed user-data under the legacy layout, migrate the DeerFlow data directory before relying on the new PVC subPath. Mount the same PVC path that the gateway uses as its DeerFlow base directory, then run the existing user-isolation migration script:

```bash
cd backend
PYTHONPATH=. python scripts/migrate_user_isolation.py --dry-run
PYTHONPATH=. python scripts/migrate_user_isolation.py --user-id <target-user-id>
```

This moves legacy `threads/{thread_id}/user-data` data under `users/<owner>/threads/{thread_id}/user-data`, which matches the new provisioner PVC subPath when the gateway base directory is mounted at `deer-flow/` on the PVC. `<owner>` is the thread's `user_id` in the `threads_meta` table of the gateway's configured database (`default` when none is recorded), so run the script with the gateway's `config.yaml` and database settings; if that table cannot be read, it stops without moving anything. Pass `--allow-missing-thread-owners` only when the install never recorded thread owners. `--user-id` picks who inherits un-owned global data (memory, `USER.md`, legacy custom agents). Run the migration while no gateway or sandbox Pods are writing to those paths.

Before this fix, the script never found the database and moved every legacy thread to `users/default/threads/`. Re-running it does nothing then, because `threads/` is gone. To recover, stop the gateway and list the threads with a real owner:

```sql
SELECT thread_id, user_id FROM threads_meta WHERE user_id IS NOT NULL AND user_id <> 'default';
```

Move each listed `users/default/threads/{thread_id}` that exists back to `threads/{thread_id}`, then run the script again (dry run first). Threads whose owner is `default` or not recorded stay where they are. If an owner has used the thread since, `users/<owner>/threads/{thread_id}` already exists; the script never overwrites it and sets the old copy aside in `migration-conflicts/{thread_id}` for you to merge by hand.

### Skills mounts

In hostPath mode, the Gateway materializes enabled-only views under `skills_view/public`
and `users/{user_id}/skills_view/{custom,legacy}` beneath `DEER_FLOW_HOST_BASE_DIR`.
An explicit Agent skills policy supplies four read-only category mounts from
`users/{user_id}/threads/{thread_id}/skills_view`, replacing the default mounts.

For PVC deployments, set `sandbox.thread_skill_views: true` in the Gateway
configuration to use thread views for ordinary chats as well. Configure
`USERDATA_PVC_NAME` with the claim that backs the Gateway's state directory at
the `deer-flow` subpath, and give both services the same `DEER_FLOW_HOST_BASE_DIR`.
The Gateway projects the requesting user's enabled public, custom, legacy and
integration skills before sandbox acquisition. The provisioner mounts the four
read-only directories from `deer-flow/users/{user_id}/threads/{thread_id}/skills_view/{category}`
on the user-data claim. The Gateway stores a copy per thread and refreshes it at
the start of a run when the catalog has changed. With this setting enabled,
each run walks and hashes the full effective skill catalog and the existing
thread view to check for changes. This happens before lazy sandbox acquisition,
including on runs that never use a sandbox tool or that reuse a warm sandbox.
Large catalogs on NFS-backed user-data claims can add latency to each run.

By default an unrestricted thread without a thread view uses the configured
`SKILLS_PVC_NAME` fallback. `SKILLS_PVC_SUBPATH_TEMPLATE` optionally selects an
operator-populated directory in that claim. Disabling `sandbox.thread_skill_views`
prevents ordinary chats from creating new views. Later runs still refresh and
mount any existing view. To return an existing unrestricted thread to the
fallback on its next sandbox creation, disable the setting and remove
`deer-flow/users/{user_id}/threads/{thread_id}/skills_view` from the user-data
claim. Explicit Agent skills policies continue to create thread views as needed.

**hostPath skills volumes require the gateway and the K8s node to see the same `DEER_FLOW_HOST_BASE_DIR`** (single-node deployment, or NFS/shared storage mounted at that path on every node). The gateway writes the projection there before every sandbox acquire, so as long as that path is shared, the directory the provisioner mounts always exists by the time the Pod is scheduled — even a boot-time rebuild failure for one user self-heals on their next acquire, before the provisioner is called. `skills-custom` and `skills-legacy` use hostPath type `Directory` (not `DirectoryOrCreate`): if the shared-storage assumption is violated — the gateway wrote to a different node than the one the Pod lands on — Pod creation now fails visibly instead of silently mounting an empty directory. Use `SKILLS_PVC_NAME` instead of hostPath for genuinely multi-node clusters without shared storage.

### Important: K8S_API_SERVER Override

If your kubeconfig uses `localhost`, `127.0.0.1`, or `0.0.0.0` as the API server address (common with OrbStack, minikube, kind), the provisioner **cannot** reach it from inside the Docker container. 

**Solution**: Set `K8S_API_SERVER` to use `host.docker.internal`:

```yaml
# docker-compose-dev.yaml
provisioner:
  environment:
    - K8S_API_SERVER=https://host.docker.internal:26443  # Replace 26443 with your API port
```

Check your kubeconfig API server:
```bash
kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}'
```

**TLS verification stays on.** Overriding the address does not turn off certificate
verification. The provisioner reuses the kubeconfig's CA and verifies against the
original kubeconfig address, so a certificate issued for `127.0.0.1` or
`localhost` still matches after the host is rewritten to `host.docker.internal`.

If the kubeconfig sets `insecure-skip-tls-verify`, verification is re-enabled for
the overridden connection, because the address now crosses to a different network
hop. Keep it disabled only with an explicit opt-in (below).

If the API server certificate does not cover the original kubeconfig host, point
the client at the right name and CA explicitly:

```yaml
services:
  provisioner:
    environment:
      - K8S_API_SERVER=https://host.docker.internal:26443
      - K8S_API_SERVER_TLS_SERVER_NAME=my-cluster.local
      # Optional, when the kubeconfig does not carry a CA. The file must exist
      # inside the container, so mount it:
      - K8S_API_SERVER_CA_FILE=/certs/ca.pem
    volumes:
      - ./ca.pem:/certs/ca.pem:ro
```

If the kubeconfig address is a wildcard bind address such as `0.0.0.0` or `::`, it
is kept as the name to verify against, because a privately issued certificate can
list it as an IP SAN. When the certificate lists other names instead, the match
fails and the provisioner logs which address it verified; set
`K8S_API_SERVER_TLS_SERVER_NAME` to a name the certificate does list.

`K8S_API_SERVER_CA_FILE` replaces the CA the client trusts. It is applied while
the kubeconfig is loaded, so it takes effect even when the kubeconfig's own
`certificate-authority` path does not resolve inside the container, and it
replaces an embedded `certificate-authority-data` bundle as well. The bundle is
embedded as `certificate-authority-data` on that private copy, so exec
credential plugins that read the cluster info from `KUBERNETES_EXEC_INFO`
receive it too. The substitution is private to that load: the mounted kubeconfig
file is never rewritten. The CA file itself must exist inside the container, so
mount it; a relative path resolves against the provisioner working directory.
The variable has no effect without `K8S_API_SERVER`, and a missing file is
tolerated under `K8S_API_SERVER_INSECURE` because verification is off there.

The name to verify against is normalized the way the client normalizes it:
internationalized names are IDNA-encoded, and trailing dots are stripped. A
kubeconfig addressing `api.example.com.` therefore still matches a certificate
issued for `api.example.com`.

Only for a trusted local cluster, where you accept the risk of a man-in-the-middle
between the container and the API server, set `K8S_API_SERVER_INSECURE=1`. It
disables verification and logs a warning. The address must still use `https`:
turning off certificate verification does not require sending the credential in
cleartext, and a self-signed local cluster serves TLS anyway.

## Prerequisites

### Host Machine Requirements

1. **Kubernetes Cluster**: 
   - Docker Desktop with Kubernetes enabled, or
   - OrbStack (built-in K8s), or
   - minikube, kind, k3s, etc.

2. **kubectl Configured**:
   - `~/.kube/config` must exist and be valid
   - Current context should point to your local cluster

3. **Kubernetes Access**:
   - The provisioner needs permissions to:
     - Get/list/create/delete and patch Pods in the `deer-flow` namespace (patch
       writes the adoption mark a concurrent creator records)
     - Get/list/create/delete Services in the `deer-flow` namespace
     - Read Namespaces (to create `deer-flow` if missing)

4. **Host Paths**:
   - `DEER_FLOW_HOST_BASE_DIR` and `THREADS_HOST_PATH` must be **absolute paths on the host machine**
   - These paths are mounted into sandbox Pods via K8s HostPath volumes
   - The paths must exist and be readable by the K8s node

### Docker Compose Setup

The provisioner runs as part of the docker-compose-dev stack. Set its key in the
root `.env` first, and reference it from `config.yaml`:

```bash
# .env
PROVISIONER_API_KEY=<output of: openssl rand -hex 32>
```

```yaml
# config.yaml
sandbox:
  use: deerflow.community.aio_sandbox:AioSandboxProvider
  provisioner_url: http://provisioner:8002
  provisioner_api_key: $PROVISIONER_API_KEY
```

```bash
# Start Docker services (provisioner starts only when config.yaml enables provisioner mode)
make docker-start

# Or start just the provisioner, from the repository root. Compose reads
# ${VAR} values from --env-file, and the host paths need DEER_FLOW_ROOT.
DEER_FLOW_ROOT="$PWD" docker compose -p deer-flow-dev -f docker/docker-compose-dev.yaml --env-file .env up -d provisioner
```

The compose file:
- Mounts your host's `~/.kube/config` into the container
- Adds `extra_hosts` entry for `host.docker.internal` (required on Linux)
- Configures environment variables for K8s access
- Passes `PROVISIONER_API_KEY` from `.env` to the provisioner and the gateway

## Testing

### Manual API Testing

The provisioner port is not published to the host, so the requests run inside
its container. `/api/*` requests send the key the container runs with.

```bash
# Health check
docker exec deer-flow-provisioner curl http://localhost:8002/health

# The key the provisioner checks
PROVISIONER_API_KEY=$(docker exec deer-flow-provisioner printenv PROVISIONER_API_KEY)

# Create a sandbox (via provisioner container for internal DNS)
docker exec deer-flow-provisioner curl -X POST http://localhost:8002/api/sandboxes \
  -H "X-API-Key: $PROVISIONER_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"sandbox_id":"test-001","thread_id":"thread-001","user_id":"user-001"}'

# Check sandbox status
docker exec deer-flow-provisioner curl -H "X-API-Key: $PROVISIONER_API_KEY" http://localhost:8002/api/sandboxes/test-001

# List all sandboxes
docker exec deer-flow-provisioner curl -H "X-API-Key: $PROVISIONER_API_KEY" http://localhost:8002/api/sandboxes

# Verify Pod and Service in K8s
kubectl get pod,svc -n deer-flow -l sandbox-id=test-001

# Delete sandbox
docker exec deer-flow-provisioner curl -X DELETE -H "X-API-Key: $PROVISIONER_API_KEY" http://localhost:8002/api/sandboxes/test-001
```

### Verify from Backend Containers

Once a sandbox is created, the backend containers (gateway, langgraph) can access it:

```bash
# Get sandbox URL from provisioner
PROVISIONER_API_KEY=$(docker exec deer-flow-provisioner printenv PROVISIONER_API_KEY)
SANDBOX_URL=$(docker exec deer-flow-provisioner curl -s -H "X-API-Key: $PROVISIONER_API_KEY" http://localhost:8002/api/sandboxes/test-001 | jq -r .sandbox_url)

# Test from gateway container
docker exec deer-flow-gateway curl -s $SANDBOX_URL/v1/sandbox
```

## Troubleshooting

### Issue: `401 Unauthorized` from `/api/*`

**Cause**: The request has no `X-API-Key` header, the key does not match
`PROVISIONER_API_KEY`, or `PROVISIONER_API_KEY` is empty on the provisioner.
The provisioner logs `provisioner auth rejected` for each such request.

**Solution**:
- Set `PROVISIONER_API_KEY` in the root `.env`
- Set `sandbox.provisioner_api_key: $PROVISIONER_API_KEY` in `config.yaml`, so
  the Gateway sends the same key
- Recreate the containers with `make docker-stop` and `make docker-start`.
  `scripts/docker.sh restart` keeps the environment the containers were created
  with
- Verify that both containers run with the same nonempty value. This compares
  the keys without printing them:
  ```bash
  provisioner_key=$(docker exec deer-flow-provisioner printenv PROVISIONER_API_KEY)
  gateway_key=$(docker exec deer-flow-gateway printenv PROVISIONER_API_KEY)
  if [ -z "$provisioner_key" ]; then echo "provisioner key is empty"
  elif [ "$provisioner_key" != "$gateway_key" ]; then echo "keys differ"
  else echo "keys match"; fi
  ```

### Issue: "Kubeconfig not found"

**Cause**: The kubeconfig file doesn't exist at the mounted path.

**Solution**: 
- Ensure `~/.kube/config` exists on your host machine
- Run `kubectl config view` to verify
- Check the volume mount in docker-compose-dev.yaml

### Issue: "Kubeconfig path is a directory"

**Cause**: The mounted `KUBECONFIG_PATH` points to a directory instead of a file.

**Solution**:
- Ensure the compose mount source is a file (e.g., `~/.kube/config`) not a directory
- Verify inside container:
  ```bash
  docker exec deer-flow-provisioner ls -ld /root/.kube/config
  ```
- Expected output should indicate a regular file (`-`), not a directory (`d`)

### Issue: "Connection refused" to K8s API

**Cause**: The provisioner can't reach the K8s API server.

**Solution**:
1. Check your kubeconfig server address:
   ```bash
   kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}'
   ```
2. If it's `localhost` or `127.0.0.1`, set `K8S_API_SERVER`:
   ```yaml
   environment:
     - K8S_API_SERVER=https://host.docker.internal:PORT
   ```

### Issue: TLS certificate verification fails after setting K8S_API_SERVER

**Cause**: The API server certificate does not cover the original kubeconfig
address (for example it was issued for a DNS name while the kubeconfig uses
`127.0.0.1`), or the kubeconfig has no CA. Verification is on by default.

**Solution**:
1. Set the name the certificate was issued for:
   ```yaml
   environment:
     - K8S_API_SERVER_TLS_SERVER_NAME=my-cluster.local
   ```
2. Provide the CA bundle if the kubeconfig does not carry one. The file must be
   mounted into the container:
   ```yaml
   environment:
     - K8S_API_SERVER_CA_FILE=/certs/ca.crt
   volumes:
     - ./ca.crt:/certs/ca.crt:ro
   ```
3. Only for a trusted local cluster, fall back to `K8S_API_SERVER_INSECURE=1`.
   This disables verification and logs a warning.

### Issue: "File does not exist" for a certificate authority when starting

**Cause**: The kubeconfig references `certificate-authority` by a host file path
that is not mounted into the provisioner container, and no override supplies a
readable bundle.

**Solution**: Mount a CA bundle and point `K8S_API_SERVER_CA_FILE` at it. The
override is applied while the kubeconfig loads, so it replaces the unreadable
path. Without an override, mount the referenced file at a path that resolves
inside the container, or switch the kubeconfig to embedded
`certificate-authority-data`.

### Issue: "Unprocessable Entity" when creating Pod

**Cause**: HostPath volumes contain invalid paths (e.g., relative paths with `..`).

**Solution**: 
- Use absolute paths for `DEER_FLOW_HOST_BASE_DIR` and `THREADS_HOST_PATH`
- Verify the paths exist on your host machine:
  ```bash
  ls -la /path/to/skills
  ls -la /path/to/backend/.deer-flow/threads
  ```

### Issue: Pod stuck in "ContainerCreating"

**Cause**: Usually pulling the sandbox image from the registry.

**Solution**:
- Pre-pull the image: `make docker-init`
- Check Pod events: `kubectl describe pod sandbox-XXX -n deer-flow`
- Check node: `kubectl get nodes`

### Issue: Cannot access sandbox URL from backend

**Cause**: The backend cannot resolve or reach the sandbox ClusterIP Service DNS. This usually means the backend is not running inside the same Kubernetes cluster/network or cluster DNS/network policy is blocking access.

**Solution**:
- Verify the Service exists: `kubectl get svc -n deer-flow`
- In NodePort mode, test from the backend container: `curl http://$NODE_HOST:NODE_PORT/v1/sandbox`
- In ClusterIP mode, test from the backend Pod: `curl http://sandbox-XXX-svc.deer-flow.svc.cluster.local:8080/v1/sandbox`
- Check `NODE_HOST` for NodePort deployments, or cluster DNS / NetworkPolicy / service mesh rules for ClusterIP deployments

## Running several replicas

The provisioner keeps no state of its own between requests, so several
replicas can serve the same backend behind one load-balanced Service (the Helm
chart's `provisioner.replicas`; compose runs a single container):

- The sandbox Pods and Services it creates carry the labels it later queries
  (`app=deer-flow-sandbox`, `sandbox-id`). They are the only registry: create,
  status, list and delete all read the Kubernetes API, never a process-local
  table, so any replica can answer for a sandbox another replica created.
- `POST /api/sandboxes` is idempotent across replicas. Two creates for the same
  `sandbox_id` that race on different replicas both succeed: the loser's Pod
  and Service creates return `409 AlreadyExists`, which the handler treats like
  its own success before reading the winner's objects back (including
  `MAX_SHELL_SESSIONS`, so a lower-capacity winner is still reported to the
  Gateway as `409`). Several Gateway Pods already run this race against a
  single provisioner. When a Service create fails for another reason, the
  handler rolls back only a Pod it created itself, and only once the Service
  is confirmed absent. A create that serves a Pod it did not create, a create
  whose own Pod was replaced by the time it reads the response, and the fast
  path that returns an existing sandbox all mark the Pod before reporting it
  Running. The mark is a strategic merge patch that carries the UID the create
  attested (before the access-URL wait, the UID it just read) in the Pod's
  immutable `metadata.uid`, so the API server rejects it when the name now
  addresses a same-name replacement; a stale create cannot mark a replacement
  behind a peer's Running response, and a matching UID merges only the adoption
  annotation. Every path that marks the Pod then rejects a Pod that is
  terminating, or whose UID no longer matches the one it attested, after the
  mark lands, reporting `409` instead of Running. A create that lost the Pod
  race marks the Pod once before the access-URL wait and again after the final
  attestation, so a rollback that runs during the wait keeps the Pod; when a
  rollback commits before the pre-adoption mark, that create reports `409` or
  `500` to the retrying Gateway, unless another create has meanwhile placed a
  new Pod under the name, which the final attestation marks before Running. The
  rollback checks the mark and deletes
  conditionally on the UID its own create returned and the resourceVersion it
  read, so a Pod behind a Running create response is never torn down. This
  coordination only holds once every replica runs this version: during a
  rolling upgrade, a replica on the previous image does not read the adoption
  mark and can still delete a Pod that another replica adopted.
- A Pod whose create committed while its Service write failed can be left
  with no Service and would stay invisible to `GET /api/sandboxes`, which
  enumerates Services. A sweep at startup, and inline on creates that reach
  the creation path, deletes those leftovers once they are older than a
  ten-minute grace period, so a caller that never retries does not leak them
  past the next provisioner restart or such a create; each candidate is
  re-read and deleted only while its listed UID still matches, and the Service
  is read again before that Pod re-read and conditional delete, so a Service
  created or restored after the list keeps the Pod. A Service created between
  that recheck and the delete can still lose the race: the concurrent create
  then reports `409` while the Pod is terminating, or `500` once it is gone,
  never Running. A Pod carrying a live adoption mark (the current Pod's UID, or the
  legacy `true`) is never swept (if `destroy_sandbox` deletes the Service but
  fails to delete such a Pod, it needs manual cleanup).
- `DELETE /api/sandboxes/{sandbox_id}` tolerates `404`, so two replicas
  deleting the same sandbox both return success.
- NodePorts are allocated by the API server when the Service is created; the
  provisioner only reads the assigned port back.
- No replica runs a background loop or keeps a process-local cache: the
  orphan sweep runs at startup and inline on create, and `/api/capabilities`
  is derived from environment variables every replica of one Deployment
  shares.

At startup the provisioner waits for the kubeconfig, initializes the client,
ensures the namespace exists, and then runs the orphan sweep as a best-effort
step that cannot stop startup. When `K8S_NAMESPACE` does not exist yet, two
replicas starting together can both see `404` and race to create it; the
loser's `409 AlreadyExists` is treated as "the namespace exists", so both
replicas start. Under the Helm chart the provisioner runs inside the namespace
it manages, so this path never runs there.

## Security Considerations

1. **HostPath volumes** use node-local paths by default. For production, store Gateway state on the shared user-data PVC and use per-thread skills views as described above.

2. **Resource Limits**: Each sandbox Pod has CPU, memory, and storage limits to prevent resource exhaustion.

3. **Network Isolation**: Sandbox Pods run in the configured namespace and are exposed through NodePort or ClusterIP Services. Prefer ClusterIP with NetworkPolicies for in-cluster deployments.

4. **kubeconfig Access**: The provisioner has full access to your Kubernetes cluster via the mounted kubeconfig. Run it only in trusted environments.

5. **Image Trust**: The sandbox image should come from a trusted registry. Review and audit the image contents.

6. **Sandbox Pod Identity**: New sandbox Pods use the namespace's `default` ServiceAccount but set `automountServiceAccountToken: false` and `enableServiceLinks: false`. Sandboxed code receives neither a ServiceAccount token nor same-namespace Service environment variables. DNS resolution is unchanged, and the API server's `KUBERNETES_*` link variables (including `KUBERNETES_SERVICE_HOST` and `KUBERNETES_SERVICE_PORT`) are still injected. A sandbox that needs a cluster endpoint must receive it explicitly through the Gateway's `sandbox.environment` map. Existing Pods keep the spec they were created with until they are recreated, and a provisioner that predates this change does not apply it.

7. **Sandbox Container Hardening**: The sandbox container sets `allowPrivilegeEscalation: false` and drops all Linux capabilities except `CHOWN`, `FOWNER`, `SETUID`, `SETGID`, and `DAC_OVERRIDE`. The default AIO image's entrypoint starts as root, creates its runtime user, uses `su` to drop to it, lets the root nginx master write gem-owned logs, and (on AIO 1.11.x) runs `chmod /run/user/1000`; those five capabilities cover that path. This matches the local Docker backend's capability and no-new-privileges defaults. The container still starts as root and keeps the compatibility capabilities for its lifetime, so this narrows rather than removes the container's privileges; the provisioner has no environment switch to relax the set, so an image that needs another capability needs a provisioner build that extends the allowlist. These Pods set no `seccompProfile`. When neither the Pod nor the container specifies a profile, the kubelet requests `Unconfined`; with `seccompDefault` enabled, it requests `RuntimeDefault`. `RuntimeDefault` may prevent the AIO Chromium browser from starting. Pod Security Admission does not choose a profile, but a `restricted` namespace rejects this Pod because it starts as root, adds capabilities, and sets no `seccompProfile`. Existing Pods keep their original spec until they are recreated, and a provisioner that predates this change does not apply it. A configured sandbox port below 1024 adds the safe `net.ipv4.ip_unprivileged_port_start=0` sysctl, which the cluster must allow (kubelet safe list since Kubernetes 1.22; kernel 4.11+); a higher port adds none, so a secondary low port depends on the runtime's effective port floor (see [Custom sandbox image](#custom-sandbox-image)).

## Future Enhancements

- [ ] Support for custom resource requests/limits per sandbox
- [x] PersistentVolume support for larger data requirements
- [ ] Automatic cleanup of stale sandboxes (timeout-based)
- [ ] Metrics and monitoring (Prometheus integration)
- [ ] Multi-cluster support (route to different K8s clusters)
- [ ] Pod affinity/anti-affinity rules for better placement
- [ ] NetworkPolicy templates for sandbox isolation
