# DeerFlow Helm Chart

Deploys the full DeerFlow stack to Kubernetes: **gateway** (backend + embedded
LangGraph runtime), **frontend** (Next.js), **nginx** (internal reverse proxy
preserving the compose routing), and the **provisioner** (K8s-native sandbox
that spawns code-execution Pods on demand).

This chart translates the production `docker/docker-compose.yaml` into native
Kubernetes resources. No existing repo files are modified.

## Prerequisites

- A Kubernetes cluster (Docker Desktop K8s, OrbStack, kind, k3d, or a real cluster).
- `kubectl` + `helm` 3.8+ installed (OCI registry support stabilized in 3.8; earlier 3.x needs `HELM_EXPERIMENTAL_OCI=1`).
- The three DeerFlow images — either the published ones (see "Install the
  published chart" below) or built locally (see step 1).
- An Ingress controller (e.g. ingress-nginx) if you enable `ingress`.

## Install the published chart (GHCR)

The chart and all three images are published to GHCR on every `v*` release tag
(see `.github/workflows/container.yaml` and `chart.yaml`). Skip the build step
and install directly:

```bash
helm install deer-flow oci://ghcr.io/<owner>/charts/deer-flow \
  --version <version> \
  -n deer-flow --create-namespace \
  -f my-values.yaml
```

where `<owner>` is the GitHub owner the chart is published from and `<version>`
matches the release tag without the leading `v` (tag `v0.1.0` → `--version
0.1.0`).

> **Note:** the helm chart is new in 2.1.0 - no chart was published before it.
> It publishes to `oci://ghcr.io/<owner>/charts/deer-flow` (the `charts/` prefix
> keeps it distinct from the `deer-flow-{backend,frontend,provisioner}` image
> packages).

Point the chart at the published images:

```yaml
image:
  registry: ghcr.io/<owner>     # owner prefix; images are <owner>/deer-flow-<name>
  tag: "v<version>"             # full Git release tag, e.g. v2.2.0
  pullSecrets:
    - { name: regcred }         # only if the GHCR package is private
```

The chart's `gatewayImage` / `frontendImage` / `provisionerImage` defaults
already match the published image names (`deer-flow-backend`,
`deer-flow-frontend`, `deer-flow-provisioner`), so only `registry` and `tag`
are required. New GHCR packages default to **private** — flip the package to
public in its GHCR settings page for unauthenticated pulls, otherwise create a
pull secret (step 1) and reference it via `image.pullSecrets`.

> The OCI chart and the images are versioned independently of the chart's
> `appVersion`; always set `image.tag` to the release that matches your chart
> `--version` unless you have a reason to pin differently.

`image.gatewayTag`, `image.frontendTag` and `image.provisionerTag` override
`image.tag` for one image, e.g. a backend you rebuild on top of a release
(`v2.2.0-custom.1`) while the frontend stays on the published `v2.2.0`.
They must be strings: `--set image.gatewayTag=20261118` passes an integer and
fails the render, so quote a numeric tag in YAML (`gatewayTag: "20261118"`) or
use `--set-string image.gatewayTag=20261118`.

## 1. Build & push images (custom builds only)

Skip this section if you're using the published chart above. To build the
images yourself from the existing Dockerfiles:

```bash
REGISTRY=ghcr.io/yourorg
TAG=latest

# backend - build with the `postgres` extra so multi-replica deploys can use
# shared Postgres, and `opensandbox` for OpenSandboxProvider (matches the
# published image)
docker build -t $REGISTRY/deer-flow-backend:$TAG --build-arg UV_EXTRAS=postgres,opensandbox -f backend/Dockerfile .
# frontend
docker build -t $REGISTRY/deer-flow-frontend:$TAG -f frontend/Dockerfile .
# provisioner
docker build -t $REGISTRY/deer-flow-provisioner:$TAG -f docker/provisioner/Dockerfile docker/provisioner

docker push $REGISTRY/deer-flow-backend:$TAG
docker push $REGISTRY/deer-flow-frontend:$TAG
docker push $REGISTRY/deer-flow-provisioner:$TAG
```

These names match the chart's `gatewayImage` / `frontendImage` /
`provisionerImage` defaults, so only `image.registry` and `image.tag` need to
point at them.

If your registry needs auth, create a pull secret:

```bash
kubectl create secret docker-registry regcred \
  --docker-server=ghcr.io \
  --docker-username=youruser \
  --docker-password=yourtoken \
  -n deer-flow
```

## 2. Configure values

Copy and edit `values.yaml` → `my-values.yaml`. At minimum set:

```yaml
image:
  registry: ghcr.io/yourorg
  tag: latest
  pullSecrets:
    - { name: regcred }

ingress:
  enabled: true
  className: nginx
  host: deer-flow.example.com
  tls:
    enabled: true
    secretName: deer-flow-tls

secrets:
  OPENAI_API_KEY: sk-...
  # add channel tokens, search keys, etc. as needed
```

`image.registry` prefixes the DeerFlow gateway, frontend, and provisioner
images. In a cluster that pulls only from a mirror, set the full BusyBox
repository for `init-home` and `init-extensions` in the same values file.

```yaml
gateway:
  initContainers:
    image:
      repository: registry.example.com/mirror/busybox
      tag: "1.36"
```

Set `nginx.image.repository`, `postgresql.image.repository`, and
`redis.image.repository` separately for the corresponding bundled services.

The default ingress annotations permit a 100 MiB local `.skill` archive plus
multipart framing, stream request bodies without ingress buffering, and allow
up to 600 seconds for a response, which the API requests that wait on a model
call or a whole run all need — skill install and custom-skill edits (each file
is scanned by an LLM), `/api/threads/{id}/compact`, `/api/input-polish`, and
`/api/runs/wait`. If you replace `ingress.annotations`, preserve equivalent
size, streaming, and response-timeout settings for your ingress controller, or
local skill uploads may fail before DeerFlow completes the installation and
those requests may time out while Gateway is still working — for
`/api/runs/wait` the disconnect also cancels the run.

Provide your model config under `config` (keep secrets as `$VAR` references —
they resolve from the `secrets` map):

```yaml
config: |
  config_version: 73
  models:
    - name: gpt-4
      use: langchain_openai:ChatOpenAI
      model: gpt-4
      api_key: $OPENAI_API_KEY
      request_timeout: 600.0
  sandbox:
    use: deerflow.community.aio_sandbox:AioSandboxProvider
    provisioner_url: http://provisioner:8002
    provisioner_api_key: $PROVISIONER_API_KEY   # injected from the app Secret
  database:
    backend: postgres
    postgres_url: $DATABASE_URL
    pool_recycle: 300
    command_timeout: 30
  checkpointer:
    type: postgres
    connection_string: $DATABASE_URL
  stream_bridge:
    type: redis   # cross-pod SSE; URL from DEER_FLOW_STREAM_BRIDGE_REDIS_URL
  knowledge_base:
    enabled: true
    scope_selection_enabled: false
    # Provider connection/retrieval settings belong on the knowledge_search tool.
  # Tools MUST be listed explicitly - the agent gets none otherwise
  # (BUILTIN_TOOLS only adds present_file + ask_clarification). The chart
  # default in values.yaml enables the sandbox tools + web tools (web_search,
  # web_fetch, image_search - no API key); when you override `config:`, copy
  # them in. Full list in values.yaml / config.example.yaml. The web tools need
  # outbound egress from the gateway pod.
  tool_groups:
    - name: web
    - name: file:read
    - name: file:write
    - name: bash
    - name: knowledge
  tools:
    - name: web_search
      group: web
      use: deerflow.community.ddg_search.tools:web_search_tool
      max_results: 5
    - name: web_fetch
      group: web
      use: deerflow.community.jina_ai.tools:web_fetch_tool
      timeout: 10
    - name: image_search
      group: web
      use: deerflow.community.image_search.tools:image_search_tool
      max_results: 5
    - name: knowledge_search
      group: knowledge
      use: deerflow.community.ragflow.tools:knowledge_search_tool
      base_url: http://ragflow:9380
      api_key: $RAGFLOW_API_KEY
    - name: list_knowledge_bases
      group: knowledge
      use: deerflow.community.ragflow.tools:list_knowledge_bases_tool
    - name: bash
      group: bash
      use: deerflow.sandbox.tools:bash_tool
    # also: ls, read_file, glob, grep, write_file, str_replace (see values.yaml)
```

`$DATABASE_URL` is injected from the postgres Secret (see below). The
`checkpointer:` section is required for multi-replica operation — the LangGraph
Store (cross-thread memory + thread list) reads it and does not fall back to
`database:`. `stream_bridge.type: redis` is the default and routes live SSE
events through the bundled redis StatefulSet (or `redis.external`).
Because `config:` is a single override blob, a partial `config:` replaces the
chart default entirely - keep the `tools:`/`tool_groups:` block (or the agent
will have no tools) and the `sandbox:`/`database:`/`checkpointer:`/`stream_bridge:`
sections shown above.

`extensionsConfig` is an initial seed, not a live read-only mount. An init
container copies it into
`/app/backend/.deer-flow/extensions-config/extensions_config.json`, where the
Gateway can persist MCP and skill-state API updates. With
`persistence.home.enabled: true`, the runtime file is kept on the home PVC and
is not overwritten by later Helm upgrades; delete that runtime file before a
pod restart only when you intentionally want a changed `extensionsConfig` seed
to replace it. With persistence disabled, the writable copy uses `emptyDir`
and is reseeded whenever the Pod is replaced.

## 3. Install (from a local chart checkout)

For a custom build or local development, install from the chart directory:

```bash
helm install deer-flow deploy/helm/deer-flow \
  -n deer-flow --create-namespace \
  -f my-values.yaml
```

## 4. Verify

```bash
kubectl -n deer-flow get pods
kubectl -n deer-flow port-forward svc/nginx 2026:2026
curl http://localhost:2026/health          # gateway liveness via nginx
curl http://localhost:2026/health/ready    # readiness: database, checkpointer, stream_bridge, provisioner
```

If you changed `nginx.service.port` in your values, use that port on both
sides of `port-forward` and in the URLs above.

`/health/ready` is what the gateway `readinessProbe` hits. It answers 503 while
Postgres or the Redis stream bridge is unreachable (`stream_bridge: unreachable`),
so those pods leave the Service instead of accepting runs they cannot stream.
The `provisioner` field reports the provisioner's own `/health` but never
changes the status code: every gateway pod reaches the same `provisioner`
Service, whichever replica answers.

Hit the Ingress host (map it in `/etc/hosts` for local clusters) to load the UI.

Provisioner sanity check (`/health` is unauthenticated; `/api/*` requires the
`PROVISIONER_API_KEY` the chart generates into the app Secret, so a 401 from
the gateway's sandbox calls means the two Pods disagree on that key):

```bash
kubectl -n deer-flow exec deploy/deer-flow-provisioner -- curl -s localhost:8002/health
```

## Architecture notes

- **PostgreSQL is the default database.** A bundled single-instance postgres
  StatefulSet (`postgresql.enabled: true`) runs in the namespace and the gateway
  connects via the in-cluster Service. The DSN is auto-generated into a Secret
  (key `database-url`) and injected as `DATABASE_URL`; `config.yaml` references
  it as `$DATABASE_URL` in `database.postgres_url`. Schema is bootstrapped
  automatically on gateway startup (alembic `create_all` + `stamp head`).
  For real HA, disable the bundled instance and point at a managed DB with a
  full DSN (the chart wraps it into the Secret) or with a Secret you manage
  (key `database-url`):
  ```yaml
  postgresql:
    enabled: false
    external:
      databaseUrl: postgresql://deerflow:changeme@mydb.example.com:5432/deerflow
      # or: existingSecret: my-deerflow-db   # key `database-url`
  ```

  URL-encode special characters in the DSN password (for example, `@` as
  `%40`). The chart uses an external `databaseUrl` verbatim and does not
  rewrite the DSN in a user-managed Secret.

- **Graceful shutdown & memory drain.** The gateway pod sets `terminationGracePeriodSeconds` (default 90s, overridable via `gateway.terminationGracePeriodSeconds`) plus an optional `preStop` sleep (`gateway.preStopSleepSeconds`, default 5s), and bounds uvicorn's `--timeout-graceful-shutdown` (`gateway.uvicornGracefulShutdownSeconds`, default 10s) so an idle SSE connection cannot hold up lifespan shutdown indefinitely. The grace period MUST exceed the Gateway's graceful-shutdown work — the preStop sleep, the uvicorn timeout, and the lifespan's worst case: seven hooks bounded at 5s each (startup trash sweep, notification delivery worker, channel service, scheduled task service, subagent batch service, browser sessions, MCP session pool), the 1s retrieval-warm wait, the in-flight run drain (5s) and the memory-queue drain (`memory.shutdown_flush_timeout_seconds`, default 30s), about 71s in total, plus a buffer — because the drain runs on a daemon thread and K8s SIGKILLs anything still running at the end of the grace window. K8s defaults to 30s, which SIGKILLs the drain mid-flight and silently re-introduces the memory loss the drain is fixing. `backend/tests/_gateway_shutdown_budget.py` reads these bounds from the Gateway and pins the chart and compose budgets against them. **When you raise `memory.shutdown_flush_timeout_seconds`, raise `gateway.terminationGracePeriodSeconds` to match** (preStop + uvicorn timeout + ~41s of bounded hooks and drains + memory drain + buffer).
- **Gateway replicas.** Run control is cross-pod-safe since the work tracked
  by [issue #3948](https://github.com/bytedance/deer-flow/issues/3948) landed
  (#4003, #4064, #4500): admission is a durable one-active-run-per-thread
  constraint with `Idempotency-Key` reuse, a cancel that lands on a non-owner
  Pod is recorded durably and executed by the owner on its next lease renewal,
  and a crashed Pod's runs are reclaimed by a peer once their lease expires.
  The chart's default `config` enables what that needs — Postgres for
  `database` and `checkpointer`, `run_events.backend: db`,
  `run_ownership.heartbeat_enabled: true`, and the Redis stream bridge
  (sandbox ownership leases are inferred from it) — and exports
  `DEER_FLOW_MULTI_INSTANCE=true` whenever `gateway.replicas > 1`, so the
  Gateway's startup gate verifies those prerequisites instead of staying inert
  (its worker count only sees one Pod). If you scale with `kubectl scale` or
  an HPA instead of `gateway.replicas`, set `gateway.multiInstance: true`
  first: those change the replica count without a Helm upgrade, so the
  derived declaration, the PodDisruptionBudget and the required shared
  `AUTH_JWT_SECRET` would otherwise keep their single-replica rendering.
  Mind the window between setting it and the actual scale-up: the
  PodDisruptionBudget (`minAvailable: 1`) is rendered immediately and blocks
  every voluntary eviction and node drain while only one Pod exists, so set
  `gateway.podDisruptionBudget.enabled: false` for that interim if you need
  to drain nodes first. **IM channels** run on several replicas through
  `channels.leader_lease` in `config` (default `auto`, which turns on with the
  multi-instance declaration): each platform connection is held by the one Pod
  owning that provider's row in the `channel_leases` table, a crashed holder is
  replaced within `lease_seconds + grace_seconds` plus one renewal interval
  (50 s by default) and a Pod stopped cleanly hands its providers over on the
  next heartbeat. The startup gate refuses `enabled: false` while channels are
  enabled. Credentials saved (or a disconnect made) from the web UI on any Pod
  reach the holding Pod within one renewal interval through the shared,
  encrypted `channel_runtime_configs` table. A failover loses the IM replies in
  flight on the old holder, though the runs themselves finish and their
  threads stay readable in the web UI. `gateway.replicas: 1`
  stays the default because the WeChat QR login and browser tools are still
  single-instance. Before raising replicas, also set
  `persistence.home.accessMode: ReadWriteMany` on multi-node clusters (thread
  uploads, outputs, memory and `extensions_config.json` live on that volume)
  and `agent_storage.backend: db` so custom agents are visible on every Pod.
  Memory itself is multi-instance safe on that volume (per-user file locks,
  journaled writes, and a Pod re-syncs a user's search index on its next
  search after a peer writes), but DeerMem's derived SQLite FTS5 index is
  not: SQLite WAL is unsupported on network filesystems, every Pod start would
  rebuild a shared index under its peers, and one Pod's corruption recovery
  would delete it from under them. The default `config` therefore sets
  `memory.backend_config.retrieval_index_path: /var/lib/deerflow/memory-index`,
  a Pod-local `emptyDir` the gateway Deployment mounts; keep that line when you
  override `config:` — a multi-instance gateway that leaves the index under
  the memory root logs a warning at startup. The index is rebuilt from the
  Markdown facts on every Pod start, so losing the emptyDir loses nothing.
  A `PodDisruptionBudget` (`minAvailable: 1`; an integer or a percentage
  string such as `"50%"`, while `0` fails the render -- disable the budget
  instead) is rendered automatically for a multi-instance gateway (same rule),
  and the rollout strategy is surge-then-drain (`maxSurge: 1`,
  `maxUnavailable: 0`). A single gateway whose ReadWriteOnce home PVC can't
  attach on two nodes at once needs `gateway.strategy.type: Recreate`; the
  chart then drops `rollingUpdate`, so the type alone is enough, also when
  this chart is a dependency of yours. Switching an installed release from
  the default to `Recreate` with Helm 4's server-side apply fails with
  `spec.strategy.rollingUpdate: Forbidden` when the previous release's
  manifest had no `strategy` (e.g. `gateway.strategy: null`): the API server
  defaulted `rollingUpdate`, no field manager owns it, so the apply can't
  remove it. Run that one upgrade with `--server-side=false`; its three-way
  merge patch drops `rollingUpdate`, and later upgrades can use server-side
  apply again. The sandbox
  provisioner is not on the single-instance list: it scales independently
  (next item).
- **Provisioner replicas.** `provisioner.replicas` (default 1) scales the
  sandbox provisioner. It keeps no state of its own between requests: the
  sandbox Pods and Services it creates carry the labels
  (`app=deer-flow-sandbox`, `sandbox-id`) that are its only registry; create,
  discover, list and destroy all read them back from the API server; create
  tolerates the `409 AlreadyExists` a concurrent creator on another replica
  produces (several gateway Pods already run that race against one
  provisioner) and destroy tolerates `404`; and NodePorts are allocated by the
  API server, not the provisioner. The `provisioner` Service therefore spreads
  the gateway's calls over any number of replicas without affinity. At 1
  replica it is the last single point of failure in a multi-replica gateway
  deployment: while its Pod restarts or its node drains no sandbox can be
  created or discovered (running sandboxes are unaffected; the gateway talks
  to them directly). A `PodDisruptionBudget` (`provisioner.podDisruptionBudget`,
  `minAvailable: 1`) is rendered only while `provisioner.replicas > 1` -- on a
  single replica it would block every node drain -- and the rollout strategy
  is surge-then-drain (`maxSurge: 1`, `maxUnavailable: 0`), both mirroring
  the gateway. There is no `multiInstance` switch for the provisioner because
  nothing else in the chart renders differently per replica count; scaling it
  with `kubectl scale` only leaves it without the budget.
- **Runtime-installed extensions.** The gateway gets
  `DEER_FLOW_EXTENSIONS_DIR=/var/lib/deer-flow/extensions`, a directory of its
  own on the home volume (`deer-flow/extensions`, created by `init-home`). With
  it, `deerflow extensions install` inside the gateway Pod writes only there —
  never the image's virtualenv and never the read-only `config.yaml` ConfigMap
  — so an installed extension survives a Pod recreate while
  `persistence.home.enabled` is true. Restart the Pod afterwards; nothing
  restarts it for you, and the directory is meant for a single replica. See
  [Runtime-installed extensions](../../../docs/guide/deployment.md#runtime-installed-extensions).
- **App secret.** `<release>-app` holds `BETTER_AUTH_SECRET`,
  `DEER_FLOW_INTERNAL_AUTH_TOKEN`, `AUTH_JWT_SECRET` (the session-cookie
  signing key) and `PROVISIONER_API_KEY` (the key the gateway presents to the
  sandbox provisioner), each generated once and preserved across upgrades via
  `lookup`. `existingAppSecret` points the gateway, frontend and provisioner
  at a Secret you manage instead (no `<release>-app` is generated); it must
  carry the first three keys and, while `provisioner.enabled` is true, also
  `PROVISIONER_API_KEY`: the provisioner's `verify_api_key` middleware
  answers 401 to every `/api/*` request while its key is empty or differs
  from the one the gateway sends, so a deployment without it cannot create a
  single sandbox. Each side strips surrounding whitespace from its
  configured value before comparing, so a key that arrives with a trailing
  newline (for example from `kubectl create secret --from-file`) still
  authenticates. The chart injects the same Secret value into both Pods and
  the default `config` references it as `sandbox.provisioner_api_key:
  $PROVISIONER_API_KEY` (keep that line when you override `config:`; the
  harness refuses to start when a referenced variable is unset). With
  `provisioner.enabled: false` the gateway takes `PROVISIONER_API_KEY` from
  `secrets` or `existingSecret` when you supply one, so an external
  provisioner keeps its key (the chart emits no `env` entry, which would win
  over `envFrom`); otherwise the gateway's start command defaults the
  variable to an empty string, so the default `config` still loads even when
  a user-managed provider Secret holds only model keys. `AUTH_JWT_SECRET` is
  required whenever the gateway is
  multi-instance — without it, concurrently booting Pods race to write their
  own `.jwt_secret` on the home volume and sign sessions with different keys —
  and only a single Pod may omit it and fall back to that file. **Upgrading a
  release that predates `AUTH_JWT_SECRET`** generates a new key, so every
  existing browser session is signed out once. To keep sessions, copy the key
  the gateway has been using into the Secret before upgrading; `lookup` then
  preserves it like the other app secrets:

  ```bash
  JWT=$(kubectl -n deer-flow exec deploy/deer-flow-gateway -- cat /app/backend/.deer-flow/.jwt_secret)
  kubectl -n deer-flow patch secret deer-flow-app -p "{\"stringData\":{\"AUTH_JWT_SECRET\":\"$JWT\"}}"
  ```
- **Credentials key.** The app Secret also holds `DEER_FLOW_CREDENTIALS_KEY`,
  the Fernet key the gateway encrypts stored credentials with (per-connection
  IM channel credentials, the bot credentials entered in the web UI, and
  rotating MCP OAuth refresh tokens). The chart generates it once (32 random bytes,
  urlsafe base64) and preserves it across upgrades via `lookup`; every gateway
  Pod reads the same value. **Back it up**: deleting the Secret or the release
  generates a new key, and credentials stored under the old one become
  unreadable (they are treated as missing, never as an error). To rotate,
  prepend a new key — `new,old` — and keep the old one listed until stored
  values have been rewritten. An `existingAppSecret` should carry it; the env
  entry is optional, so without it a single Pod falls back to an auto-generated
  `.credentials_key` on the home volume, while a multi-instance gateway with
  `channel_connections.enabled` or a `refresh_token` MCP OAuth server refuses
  to start. If you add the key to an
  `existingAppSecret` later, copy that file's value so stored credentials stay
  readable:

  ```bash
  KEY=$(kubectl -n deer-flow exec deploy/deer-flow-gateway -- cat /app/backend/.deer-flow/.credentials_key)
  kubectl -n deer-flow patch secret my-app-secret -p "{\"stringData\":{\"DEER_FLOW_CREDENTIALS_KEY\":\"$KEY\"}}"
  ```
- **Scheduled task recovery.** If a deployment explicitly enables
  `scheduler.multi_instance: true`, it must use shared Postgres,
  `run_ownership.heartbeat_enabled: true`, and `run_events.backend: db`.
  Scheduler startup then preserves live scheduled runs owned by another Pod,
  atomically takes over only expired leases, and fences stale post-launch
  bookkeeping. `max_concurrent_runs` is a shared global cap across Pods,
  including pre-launch dispatch reservations. Restart all Gateway Pods after
  changing these startup-only settings. IM channels remain single-instance
  regardless (see Gateway replicas above).
- **Redis stream bridge.** A bundled single-instance redis StatefulSet
  (`redis.enabled: true`, `redis:7-alpine`) runs in the namespace and the
  gateway connects via the in-cluster Service. Per-run SSE events are stored in
  Redis Streams (PR #3191) so a client connected to any gateway pod receives
  live events and reconnect resumes from `Last-Event-ID`. The URL is
  auto-generated into a Secret (key `redis-url`) and injected as
  `DEER_FLOW_STREAM_BRIDGE_REDIS_URL`; `config.yaml` sets `stream_bridge.type:
  redis` by default. No-auth by default (ClusterIP isolation, matching compose);
  set `redis.auth.password` to enable AUTH. A user-managed
  `redis.existingSecret` takes precedence over that value: the bundled server
  reads `redis-password` from the same Secret that supplies the gateway's
  `redis-url`, and stays unauthenticated when that key is absent or empty — so
  keep the URL and the raw password in agreement. For a managed Redis, disable
  the bundled instance and point at it via `redis.external`. The gateway
  readiness probe pings this Redis on every check and reports the pod unready
  while it is unreachable, since without the bridge no run can publish, stream
  or be cancelled from a peer pod.
- **Persistence.** The home PVC backs `/app/backend/.deer-flow`
  (sqlite DB, memory, custom agents, per-thread user-data). The gateway mounts
  it with `subPath: deer-flow` so the layout matches the provisioner's PVC
  user-data mode. Default `ReadWriteOnce`; use `ReadWriteMany` (NFS) on
  multi-node clusters so sandbox Pods on other nodes can mount it.
- **Provisioner RBAC.** The provisioner gets a ServiceAccount with a namespaced
  Role (get/list/watch/create/delete on pods + services, patch on pods for the
  adoption mark a concurrent creator writes) and a narrow ClusterRole
  (namespace get/create). It uses in-cluster service-account creds — no
  kubeconfig mount. The unused update/pods-exec/events verbs were dropped
  (audited against `docker/provisioner/app.py`).
- **Skills.** Disabled by default (emptyDir at `/app/skills`). Populate via
  `skills.existingClaim` or `skills.configMap`, or bake skills into a custom
  gateway image. A ConfigMap needs `skills.configMapItems` to lay out skill
  directories: its keys cannot contain `/`, so each item maps a key to a path
  such as `public/<name>/SKILL.md`.

## Security

### Enforced posture

All workloads rendered by the chart run as **non-root** with **all Linux
capabilities dropped**. No chart-managed container escalates privileges or runs
as uid 0.

| workload | runAsUser | fsGroup | writable-path handling |
|---|---|---|---|
| gateway | 1000 | 1000 | `.deer-flow` PVC group-writable via fsGroup; `PYTHONDONTWRITEBYTECODE=1` suppresses `.pyc` writes; `UV_CACHE_DIR=/tmp` |
| frontend | 1000 (`node`) | 1000 | `emptyDir` at `/app/frontend/.next/cache` (root-owned in the image) |
| nginx | 101 (`nginx`) | 101 | command writes the rendered config to `/tmp/nginx.conf` and loads `nginx -c /tmp/nginx.conf` (since `/etc/nginx` is root-owned); `emptyDir` at `/var/cache/nginx` |
| provisioner | 1000 | — | no PVC; `PYTHONDONTWRITEBYTECODE=1` |
| postgres | 999 (`postgres`) | 999 | the default `postgres:16` initializes a new database in `pgdata/` on the writable volume and reuses an existing database at the volume root |
| redis | 999 (`redis`) | 999 | official `redis:7-alpine` entrypoint detects non-root and skips the gosu dance; data PVC group-writable via fsGroup |
| computer desktop (optional) | 1000 (configurable, never 0) | 1000 | `readOnlyRootFilesystem: true`; an `emptyDir` per `computerUse.desktop.writablePaths` entry plus a memory-backed `/dev/shm`; no ServiceAccount token |

Every chart-rendered container sets:

- `runAsNonRoot: true`
- `allowPrivilegeEscalation: false`
- `capabilities.drop: ["ALL"]`
- `seccompProfile: { type: RuntimeDefault }`

All chart-rendered container ports are >1024 (8001 / 3000 / 2026 / 8002 / 5432),
so no `NET_BIND_SERVICE` capability is required.

Sandbox Pods are created at runtime by the provisioner, not by this chart. The
Pod sets `automountServiceAccountToken: false` and `enableServiceLinks: false`;
its sandbox container still starts as root because the AIO image's entrypoint
creates the runtime user, but that container's `securityContext` sets
`allowPrivilegeEscalation: false` and drops all capabilities except a
five-capability compatibility set. A `provisioner.sandboxPort` below 1024 adds the
safe `net.ipv4.ip_unprivileged_port_start=0` Pod sysctl, which the cluster must
allow (kubelet safe list since Kubernetes 1.22; kernel 4.11+). It sets no
`seccompProfile`, so when neither the Pod nor the container specifies a profile
the kubelet requests `Unconfined`; with `seccompDefault` enabled it requests
`RuntimeDefault`, which may prevent the AIO Chromium browser from starting.
A `restricted` Pod Security Admission namespace rejects this Pod. See the
[provisioner security
considerations](../../../docker/provisioner/README.md#security-considerations).

**ConfigMap rollout.** ConfigMaps mount via `subPath`, which does **not** receive
in-place updates — a `helm upgrade` that changes only a ConfigMap would leave
pods on stale config. Each pod template carries a `checksum/*` annotation (SHA256
of the rendered ConfigMap): `checksum/config` + `checksum/extensions` on the
gateway, `checksum/nginx` on nginx. Any content change alters the pod spec and
triggers a rolling restart.

**Resource defaults.** Every workload ships with modest requests+limits in
`values.yaml`; override per workload (`gateway.resources`, `frontend.resources`,
`nginx.resources`, `provisioner.resources`, `postgresql.primary.resources`,
`redis.primary.resources`). The gateway's init containers have their own
`gateway.initContainers.resources` and `gateway.initContainers.image`.
Set `provisioner.sandboxResources` for each new sandbox Pod. See
[Kubernetes sandbox Pod resources](../../../docs/guide/sandbox.md#kubernetes-sandbox-pod-resources).
Use `provisioner.sandboxReadinessProbe` to adjust the
[readiness timing for new sandbox Pods](../../../docs/guide/sandbox.md#kubernetes-sandbox-readiness).

### Not yet enforced (deferred hardening)

These are intentionally **not** set in this chart revision. Each can be added
per-workload with testing:

- **`readOnlyRootFilesystem: true`** — makes the container's root filesystem
  immutable so a compromised process can't persist changes to the image. Not
  enabled because it requires auditing every runtime write path and mounting an
  `emptyDir` over each. Known paths:
  - gateway / frontend / nginx / provisioner: `/tmp` (uv cache, python tempfiles,
    the nginx config + pid, node temp) — one `emptyDir` at `/tmp` each.
  - postgres: `/tmp` **and** `/var/run/postgresql` (the Unix-socket dir).
  The first four are mechanical. **postgres is the hard case** — the official
  image writes its socket to `/var/run/postgresql` and isn't designed for a
  read-only root, so it may need socket-path redirection (`PGHOST`/`unix_socket_directories`).
  Optionally, add `USER` directives to the `backend/Dockerfile`,
  `frontend/Dockerfile`, and `docker/provisioner/Dockerfile` so the images are
  non-root by default (defense in depth — the chart already forces the uid via
  `securityContext`, so this is not required). A cluster enforcing the
  `restricted` Pod Security Admission standard would require this setting.
- **Provisioner RBAC narrowing.** The Role grants get/list/watch/create/delete
  on pods and services plus patch on pods in the namespace (update/pods-exec/
  events were dropped as unused). These verbs still apply to *all* Pods in the
  namespace, not just sandbox Pods — RBAC can't scope by label, so the remaining
  options are a dedicated sandbox namespace or admission control (OPA/Kyverno).
- **`startupProbe`.** Workloads have readiness + liveness probes but no startup
  probe. The gateway's `livenessProbe.initialDelaySeconds: 30` covers slow starts
  today; a `startupProbe` would let it take arbitrarily long to initialize
  without risking a liveness kill during a cold start (e.g. slow model config
  load).

None of these affect correctness of the current deployment.

### Migrating an existing volume to non-root

`fsGroup` does **not** apply to `subPath` mounts, and it changes group ownership
but not file mode — so a PVC written by an earlier **root** run (e.g. a cluster
that ran the gateway as root before enabling this hardening, or a backup restore
of root-owned files) will keep files like `.jwt_secret` at `0600 root:root`. The
non-root gateway (uid 1000) then can't read them and crashes on the first auth
request with `RuntimeError: Failed to read or persist the JWT secret at .../​.jwt_secret`.

**Fresh installs are unaffected** — uid 1000 creates every file as `1000:1000`.

To fix an existing root-written PVC, run a one-shot root pod that chowns the
volume to the gateway uid (1000), then restart the gateway:

```bash
cat <<'EOF' | kubectl apply -n deer-flow -f -
apiVersion: v1
kind: Pod
metadata: { name: fix-home-perms, namespace: deer-flow }
spec:
  restartPolicy: Never
  containers:
    - name: chown
      image: busybox:1.36
      command: ["sh", "-c"]
      args: ["chown -R 1000:1000 /home-pvc/deer-flow && chmod -R g+rwX /home-pvc/deer-flow"]
      volumeMounts:
        - { name: home, mountPath: /home-pvc }
  volumes:
    - name: home
      persistentVolumeClaim: { claimName: deer-flow-deer-flow-home }
EOF
kubectl -n deer-flow wait --for=condition=Ready pod/fix-home-perms --timeout=30s
kubectl -n deer-flow delete pod fix-home-perms
kubectl -n deer-flow rollout restart deploy/deer-flow-deer-flow-gateway
```

(On a single-node cluster the fix pod can mount the RWO PVC concurrently with the
gateway; on multi-node, scale the gateway to 0 first.) A durable alternative —
an opt-in root `volumePermissions` initContainer that chowns on every start (the
Bitnami pattern) — is not yet wired into this chart; it would introduce a root
container, so it's left as an operator decision for now.

## Sandbox Service type

The provisioner exposes each sandbox Pod behind a per-sandbox Service whose type
is controlled by `provisioner.sandboxServiceType` (default `ClusterIP`).

**`ClusterIP` (default, recommended).** The provisioner returns a cluster-DNS
URL - `http://sandbox-<id>-svc.<namespace>.svc.cluster.local:8080` - so the
gateway reaches its sandbox entirely inside the cluster network. No node IP, no
high port, and the code-execution surface is **not** bound on every node's
interfaces. This is correct for the chart, where the gateway always runs
in-cluster. For a custom DNS suffix, set `provisioner.clusterDomain` to the
cluster domain (e.g. `k8s.example.org`, without the `svc.` prefix). This sets
`K8S_CLUSTER_DOMAIN` on the provisioner. The default is `cluster.local`.
Keep the full hostname (`sandbox-<id>-svc.<namespace>.svc.<clusterDomain>`)
within 253 characters, including for existing sandboxes. If a domain change
exceeds this limit, individual lookups report a configuration error and the
list endpoint reports `service_without_endpoint` with the affected sandbox ID.

**`NodePort` (Docker-Compose/hybrid escape hatch).** Set
`provisioner.sandboxServiceType: NodePort` only when the gateway is *not* in K8s
(e.g. the compose dev path, where the gateway is a container reaching sandbox
Pods on the host's Docker Desktop K8s). The provisioner then returns
`http://{NODE_HOST}:{NodePort}`. `NODE_HOST` defaults to the provisioner pod's
node IP via the [downward API](https://kubernetes.io/docs/concepts/workloads/pods/downward-api/)
(`status.hostIP`); because a NodePort is exposed on every node, the gateway can
reach `<node-IP>:<NodePort>` on most clusters without configuration. Override
`provisioner.nodeHost` only if your CNI or network policy blocks pod->node-IP
traffic:

```bash
kubectl get nodes -o wide    # use INTERNAL-IP or EXTERNAL-IP
```

```yaml
provisioner:
  sandboxServiceType: NodePort
  nodeHost: 192.168.x.x
```

On multi-node clusters, also switch `persistence.home.accessMode` to
`ReadWriteMany` (this is orthogonal to the Service type - it governs whether a
sandbox Pod can be scheduled on a node other than the gateway's).

## Sandbox lark-cli runtime (optional)

The Lark/Feishu `lark-cli` integration needs a `lark-cli` binary inside the
sandbox. For remote/Kubernetes (provisioner) deployments the sandbox-side path
comes from an optional runtime image instead of an install-time GitHub
download. The chart exposes the same two knobs the Compose stack reads on the
provisioner:

```yaml
provisioner:
  # Pattern A - an init container copies the binaries into a shared emptyDir.
  larkCliInitImage: deer-flow/lark-cli-init:v1.0.65
  # Pattern B - a shim init container + broker sidecar owns the credentials, so
  # the plaintext config/data dirs are never mounted into the sandbox.
  # Supersedes larkCliInitImage when both are set.
  larkCliBrokerImage: deer-flow/lark-cli-broker:v1.0.65
```

Both default to empty, which leaves the feature off (legacy behavior) and makes
an in-sandbox `lark-cli` call fail with exit 127 (`command not found`). When
set, they render `LARK_CLI_INIT_IMAGE` / `LARK_CLI_BROKER_IMAGE` on the
provisioner Deployment - the names `docker/docker-compose.yaml` uses - and the
variable is omitted entirely while empty. Point them at a tag that exists in a
registry your nodes can pull from (mirror the registry prefix if you do not use
Docker Hub). The images are built from `docker/lark-cli-init` and
`docker/lark-cli-broker`; see those READMEs and the root README's Lark section
for the build/publish flow and the credential model. Broker mode is the safer
choice on a shared cluster: the app secret and OAuth tokens stay in the sidecar
instead of the sandbox container.

> An image here does not authenticate anyone by itself. The Gateway only asks
the provisioner to attach the runtime once the Lark integration pack is
installed for the user, so the sandbox gets the binary but the per-user
credentials still follow the normal install/authorize flow. The Lark
integration status reports `sandbox_runtime_mode` / `sandbox_runtime_ready` so
the Settings UI surfaces a missing runtime instead of a later
`command not found`.

## Computer Use desktop (optional)

`computerUse.desktop` deploys one isolated desktop for the `remote_cua`
Computer Use backend. It is off by default, and the chart has no default image:
set `image` to a desktop runtime image you supply. DeerFlow never defaults to
an FSL-1.1-MIT image such as `cua-spacesd`. While the desktop is enabled, the
render fails when `image` is empty, when no bearer token is available, or when
a uid/gid is `0`.

```yaml
secrets:
  CUA_ENV_TOKEN: "<random token>"   # the Gateway reads it via envFrom too
computerUse:
  desktop:
    enabled: true
    image: registry.example.com/my-desktop:1.0
    writablePaths: [/tmp, /var/tmp, /run, /home/desktop]
    networkPolicy:
      extraBlockedCIDRs: []          # add Pod/Service CIDRs outside the built-in ranges
      ingressCIDRs: []               # only for a Gateway outside the cluster
```

The chart renders a Deployment and Service `<release>-deer-flow-desktop` and two
NetworkPolicies. The Pod runs non-root with every capability dropped, a
read-only root filesystem (an `emptyDir` for each `writablePaths` entry and a
memory-backed `/dev/shm`), seccomp `RuntimeDefault`, requests and limits, and
no ServiceAccount token. The egress policy allows DNS to the `dns` Pods and the
public internet but blocks RFC 1918, CGNAT, link-local (including
`169.254.169.254`), loopback, `fc00::/7`, `fe80::/10`, the NAT64 (`64:ff9b::/96`)
forms of those IPv4 ranges and `extraBlockedCIDRs`.
The ingress policy admits only this release's Gateway Pods on `port`. The
policies cannot be turned off, and they need a CNI that enforces NetworkPolicy.

`helm install` prints the `computer_use` block to add to `config`. Read
[Kubernetes desktop template](../../../docs/guide/computer-use.md#kubernetes-desktop-template)
for the security model, and `values.yaml` for every option.

## Lint / dry-run

```bash
helm lint deploy/helm/deer-flow
helm template deer-flow deploy/helm/deer-flow -n deer-flow -f my-values.yaml | \
  kubectl apply --dry-run=client -f -
```

## Upgrading an existing GitOps deployment

### Preserve the bundled PostgreSQL password

Older releases could generate a password even when you set
`postgresql.auth.password`. On a cluster-connected Helm upgrade, the chart
reuses the password from its installed Secret for both `postgres-password`
and the Gateway connection string, even if the configured value differs.

An offline `helm template` render cannot read the installed Secret. Before
the first GitOps sync, verify that the installed Secret's `postgres-password`
can authenticate to the existing database. Supply that password as
`postgresql.auth.password` through your GitOps secret mechanism. Quote it in
YAML and keep it set for subsequent syncs. An empty value generates a fresh
password on each offline render. Changing this setting alone leaves the
database role's password on the existing volume untouched.

### Preserve StatefulSet volume claim templates

If your controller syncs `helm template` output, the chart's `lookup` cannot
read the installed StatefulSets. Kubernetes rejects changes to their
`volumeClaimTemplates`, including removal of the old `helm.sh/chart` label.
Before the first sync with this chart, read that label from each installed
`data` template. For the example release with bundled PostgreSQL and Redis:

```bash
kubectl -n deer-flow get statefulset deer-flow-deer-flow-postgres deer-flow-deer-flow-redis -o json |
  jq -r '.items[] | .metadata.name as $name | .spec.volumeClaimTemplates[]? |
    select(.metadata.name == "data") | [$name, .metadata.labels["helm.sh/chart"]] | @tsv'
```

For example, if both templates have the value `deer-flow-2.2.0`, add this
patch to the Kustomization that consumes the rendered manifests:

```yaml
patches:
  - target:
      group: apps
      version: v1
      kind: StatefulSet
      name: deer-flow-deer-flow-(postgres|redis)
      namespace: deer-flow
    patch: |-
      - op: add
        path: /spec/volumeClaimTemplates/0/metadata/labels/helm.sh~1chart
        value: deer-flow-2.2.0
```

Use your installed names, namespace and label values. If the values differ,
give each StatefulSet its own patch. Skip any StatefulSet without the label.
Keep the patch on subsequent syncs while the original StatefulSet exists.

## Uninstall

With home persistence enabled (the default), check the home PVC in Helm's
stored release manifest **before uninstalling**. Helm reads this manifest to
decide which resources to delete. If you disabled home persistence, the Gateway
uses pod-local storage and you can skip the PVC check.

```bash
helm get manifest deer-flow -n deer-flow | sed -n '/^# Source: .*\/pvc-home\.yaml$/,/^---$/p'
```

Look for `helm.sh/resource-policy: keep` under `metadata.annotations` and
note the claim's name and namespace. Older releases, including 2.2.0, can
delete the claim and its workspace files on uninstall. If the annotation is
missing, the release needs an upgrade before uninstalling.

### Save the release values before upgrading or uninstalling

Export the installed release's user-supplied values to a private file. This
captures overrides from every `-f` file and `--set` flag and may include
credentials. Keep the file for both the upgrade and the reinstall.

```bash
restore_values=$(mktemp "$HOME/deer-flow-values.XXXXXXXX") &&
  helm get values deer-flow -n deer-flow -o yaml > "$restore_values" &&
  printf 'Saved release values to %s\n' "$restore_values"
```

Once the export succeeds, check the live storage request if home persistence
is enabled. Use the claim name and namespace from the manifest above:

```bash
kubectl -n deer-flow get pvc deer-flow-deer-flow-home -o jsonpath='{.spec.resources.requests.storage}{"\n"}'
```

If you expanded the PVC outside Helm (for example, from `10Gi` to `20Gi`),
set `persistence.home.size` to the live request in the saved file, preserving
all other overrides. A stale size can cause the upgrade to fail before Helm
applies the keep annotation.

If the stored manifest lacks the keep annotation on the home PVC, upgrade
from a checkout with the fix, passing the complete saved values. Run the
upgrade against the cluster so Helm can read the installed claim template
labels on the PostgreSQL and Redis StatefulSets.

```bash
helm upgrade deer-flow deploy/helm/deer-flow -n deer-flow -f "$restore_values"
```

After an upgrade, verify that `helm status deer-flow -n deer-flow` reports
`deployed`. A failed upgrade can already have applied the PVC annotation.
Rerun the manifest check above and confirm the home PVC has the keep
annotation before uninstalling.

### Preserve the database and credentials for a reinstall

If you run bundled PostgreSQL with `postgresql.primary.persistence.enabled=false`,
back up the database before uninstalling and restore it after reinstalling.
PostgreSQL uses an `emptyDir` in this configuration and loses its data when
the Pod is removed.

The bundled PostgreSQL volume keeps its original database password. The app
also needs its original `DEER_FLOW_CREDENTIALS_KEY` to decrypt saved
credentials. Helm deletes chart-managed Secrets on uninstall and generates
new values on install. Preserve both Secrets **before uninstalling** if you
plan to reopen the workspace.

If you already manage either Secret, keep its existing reference in your values
file. For the example release with bundled PostgreSQL, use `jq` to copy each
chart-managed Secret into the same namespace under a new name. The copies
belong to the operator and survive release removal. For a customized release,
use the Secret names referenced by the Gateway's `DEER_FLOW_CREDENTIALS_KEY`
and `DATABASE_URL` environment variables. Confirm each copy succeeds before
continuing.

```bash
copy_secret() {
  kubectl -n deer-flow get secret "$1" -o json |
    jq --arg name "$2" '{apiVersion, kind, metadata: {name: $name}, type, data}' |
    kubectl -n deer-flow create -f -
}
copy_secret deer-flow-deer-flow-app deer-flow-saved-app
copy_secret deer-flow-deer-flow-postgres deer-flow-saved-postgres
```

### Uninstall the release

```bash
helm uninstall deer-flow -n deer-flow
```

To reopen the workspace, reinstall the same chart version with the same release
name and namespace. Pass the exported values, then override only the Secret
references you copied. The example below uses both copies. Omit the
corresponding `--set-string` line for each Secret you already managed, so its
exported reference stays in effect. In a new shell, set `restore_values` to
the path printed at export.

```bash
helm install deer-flow deploy/helm/deer-flow -f "$restore_values" \
  --set-string existingAppSecret=deer-flow-saved-app \
  --set-string postgresql.existingSecret=deer-flow-saved-postgres \
  -n deer-flow
```

### Discard the retained home files

After uninstalling, delete the home claim only if you intend to discard its
files. With a `Delete` reclaim policy, deleting the claim also removes its
backing storage. The example release uses the following claim.

```bash
kubectl -n deer-flow delete pvc deer-flow-deer-flow-home
```

This command removes only the home claim. With the default persistence
settings, the PostgreSQL and Redis claims survive. A fresh install that
generates a new PostgreSQL password cannot authenticate to the retained
database. Reuse the saved database credentials when reinstalling against it.
