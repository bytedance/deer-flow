# Sandbox

## Sandbox Mode

DeerFlow supports multiple sandbox execution modes:
- **Local Workspace** (files through workspace tools and configured mounts)
- **Docker Execution** (runs sandbox code in isolated Docker containers)
- **Docker Execution with Kubernetes** (runs sandbox code in Kubernetes pods via provisioner service)
- **Cloud Sandboxes** (serverless remote providers including [BytePlus veFaaS](../../backend/packages/harness/deerflow/community/vefaas_sandbox/README.md), E2B, OpenSandbox, boxd, and Tenki)

When a provider returns a structured exit code, Bash tool status follows that
code, including timeout failures. Providers that return plain text, including
AIO, use output-based status detection. A command that exits successfully can be
reported as a failure if it prints `Error:` or JSON with an `error` field.
Configured redaction and output limits still apply.

The optional [Tenki provider](../../backend/packages/harness/deerflow/community/tenki/README.md)
retains failed termination handles for retry and rejects late acquisitions after
reset or shutdown. If shutdown reports outstanding work, retry after its SDK
workers finish or the remote service recovers.
At process exit, outstanding cleanup is logged without an exception traceback.
                                   
In Local Execution, `glob` and `grep` can search the skills root (default
`/mnt/skills`) across its mounted categories. Patterns stay relative to that
root, and one result limit covers all categories. User isolation, disabled-skill
filtering and read-only mounts still apply. Configured category mounts such as
`build` or `logs` remain searchable; ignore rules apply inside each mount. A broken
category mount stops the root search, and the Gateway warning log identifies its
virtual path.

Explicit `glob` patterns and `grep` file filters can name data directories such
as `logs/*.txt`, `**/logs/*.txt` or `.cache/*.txt`, even outside the user-data
mounts. Generic searches keep ignoring those directories outside user data.
Repository metadata, dependency directories and in-flight `.upload-*.part`
files remain filtered. These rules apply on every sandbox provider, local and
remote alike: an uploaded `app.log` under `/mnt/user-data/uploads` is listed by
`ls` and found by `glob` on AIO, E2B, BoxLite, Tenki, OpenSandbox and Boxd, and
by `grep` on E2B, BoxLite, Tenki, OpenSandbox and Boxd, while the same name
inside a code checkout stays hidden unless a pattern names it. AIO's `grep`
needs an image that serves the file grep endpoint: 1.11.0 returns the uploaded
log, while the frozen `latest` tag used by default answers 404 for that
endpoint. On E2B and Tenki the label follows the path you address: a search
rooted at `/mnt/user-data` treats its whole backing home directory as user
data, including a skills root configured inside that home; addressing the home
path directly keeps the repository filter. Both providers report paths under
the backing home as virtual paths, even when the search addressed the home path
directly, so a path from `ls` can be searched again directly; that follow-up
search then carries the user-data label. Disabled-skill access checks still
apply to results under a configured skills root, whatever spelling the search
used.

Sandbox references in conversation state are server-owned. External run and
thread-state APIs reject caller-supplied `sandbox` values; when restoring a
checkpoint, the runtime resolves the reference against the authenticated user
and thread before a tool can reuse it. A missing runtime thread ID raises an
error even when the referenced sandbox is cached.

Local workspaces use the dedicated file tools. Switch to an isolated sandbox
provider for workflows that need Bash. A config that opts into host Bash with
`allow_host_bash: true` still loads with the local provider and logs a migration
warning. The sandbox catalog also recognizes the 8 built-in short IDs (`local`,
`aio`, `vefaas`, `opensandbox`, `e2b`, `boxlite`, `boxd`, `tenki`) alongside
canonical `pkg.mod:Class` paths. Gateway startup, `DeerFlowClient`
initialization, and unbound `get_sandbox_provider()` validate and bind one
process-wide sandbox configuration, failing fast on incompatible
configurations. The standard Docker Compose launcher (`make docker-start` /
`scripts/sandbox-mode.sh`) recognizes short ID `aio` and both the canonical and
legacy AIO class paths; `scripts/doctor.py` recognizes those AIO spellings and
the `local` short ID, and `scripts/dev_multi_instance.py` recognizes the same
AIO spellings, while the setup wizard writes canonical class paths and treats
`local` as local. Sandbox
prewarm and `lark-cli` runtime detection use the catalog descriptors for all
built-in identifiers. Blank, unknown, or malformed
`sandbox.use` values — as well as any class path inside the `deerflow.sandbox.local`
namespace — fail closed and keep Bash disabled. Unregistered external
`pkg.mod:Class` providers can set a
boolean `supports_isolated_bash` class attribute on their `SandboxProvider`
subclass to declare whether Bash is isolated; because capability checks do not
import modules on the event loop, this declaration takes effect once the
provider's module is loaded or the provider is initialized (before first load,
or without an explicit declaration, unregistered providers log a one-time
transitional warning and remain temporarily allowed). Changing `sandbox.use`
requires restarting the Gateway so the active provider instance and capability
checks remain consistent.

Local `read_file` and `download_file` accept only regular files. They reject
named pipes without waiting for a writer. `write_file(append=True)` can append
to a named pipe.

For Docker development and production, service startup follows the configured
sandbox mode, including when the `sandbox:` header or `use` field has a trailing
YAML comment. With an AIO provider (`sandbox.use: aio`,
`deerflow.community.aio_sandbox:AioSandboxProvider`, or the legacy module
alias), an omitted `provisioner_url`, an empty
string (`""` or `''`), or YAML null (`null`, `~`, or a blank value), including
trailing comments, selects `aio`: `provisioner` is not started and the Docker
socket overlay is enabled. This grants the gateway host root-equivalent Docker
access; see the [sandbox security notes](../../backend/docs/CONFIGURATION.md#sandbox-isolation-and-the-docker-socket-dood).
A nonempty URL selects provisioner mode without that overlay. Quoted `"null"`
and `"~"` are nonempty strings, not YAML nulls; mode detection does not validate
URLs. The default local provider never enables the socket overlay. If
`sandbox.provisioner_api_key` is set to a non-blank value while
`sandbox.provisioner_url` is empty, `AioSandboxProvider` logs a warning when the
provider is first built and uses local container sandboxes. Local sandboxes need
a Docker or Apple Container runtime, so a Kubernetes gateway without one fails
when the provider is built in a restricted network mode, or on the first sandbox
request in open mode. The provider is built lazily on the first sandbox-backed
path (or during startup when Redis-cluster ownership is configured), once per
gateway process, and the readiness target is captured at startup. Remove
`sandbox.provisioner_api_key` if local mode is intended; otherwise check the
spelling of `provisioner_url`, then restart the Gateway after correcting it. For
Docker Compose, rerun the launcher as well so it applies provisioner mode.

Local AIO sandbox port allocation stops at TCP port 65535. If the remaining
ports from the configured starting port are occupied, allocation reports
that no port is available instead of attempting an out-of-range bind.
In open network mode, a missing Docker/Apple Container CLI or a permission-denied
CLI startup returns the reserved port while reporting the original error, so
repeated attempts do not exhaust the port range. Restricted network creation
returns its reservation when no proxy could have been created or after confirming
that the proxy has been removed, including when later network cleanup fails.
An uncertain proxy keeps its reservation in the existing local cleanup ledger.
Later creation attempts do not automatically reclaim it. The reservation remains
until the existing ownership-fenced absent teardown completes or the backend
process restarts. This bookkeeping does not provide durable recovery across
backend instances.

AIO teardown failures retain a generation-bound cleanup record. Partial shutdown
reports failure and can be retried; retries verify the runtime identity and absence
before completing cleanup. Healthy replacements with the same logical ID remain
reusable, including after background recovery into the warm pool.

For local Docker, explicit `destroy` and `shutdown` can clean up a container
even when `GET /v1/sandbox` times out. The provider records the full container
ID before issuing a stop and confirms its removal through Docker. Restricted
sandboxes also record the physical IDs of their proxy and networks. An
inconclusive Docker response leaves the cleanup pending. A retry uses the
recorded IDs, and a partial shutdown retries its original targets.

If a caller may repeat `destroy` after the original cleanup has already
completed, pass `expected_container_id` with the original full Docker ID.
Once the pending record has been cleared, a fresh `destroy(sandbox_id)`
targets the currently tracked container, which may be a replacement.

After an AIO command or file request loses its connection, new tool calls stop
borrowing that client. The next acquisition for the same user and thread checks
the runtime identity and its endpoint. A healthy runtime can serve the thread
again. A confirmed exit or disappearance allows AIO to reclaim or create a
sandbox. A late release from the old client affects only that instance, even
when the replacement has the same sandbox ID.

When invoking an agent graph directly, pass a mutable context with the thread
ID to enable eager acquisition. With a missing or read-only context, the first
tool that uses AIO acquires the client for that graph invocation. It stays
available while the model decides which tool to call next, even when another
thread requests a sandbox. Tools can use files under `/tmp` across calls, and
the model can view images stored only in the remote sandbox. When thread data
is unmounted, oversized tool output is saved in the thread's sandbox so that
`read_file` can open the advertised path.

Each tool keeps its own lease through output processing. Cancelling a tool
signals its own managed shell commands and waits for any synchronous worker
using the sandbox to exit. When the graph finishes or its stream is closed,
the last owner returns the client to the warm pool. A run that only restores a
sandbox ID from a checkpoint leaves the active client alone.

On Apple Container, `--name` also sets the runtime ID. DeerFlow writes a fresh
`deerflow.generation` label on each launch. After a connection failure, it checks
that the same labelled instance owns the published API port before and after the
health request. A same-name replacement gets a fresh client. Sandboxes created
before launch labels were introduced can require operator inspection after a
failure. Keep the label unique to each launch when recreating a sandbox manually.

If verification is inconclusive, acquisition reports a retryable error and
preserves the remote resource. Examples include an unreachable Docker daemon,
a Pod in transition, and a missing Kubernetes Service for a Pod that still
exists. An older provisioner or container runtime that cannot attest which
generation is present can also require operator inspection. Recovery happens
on demand. If the response to a submitted shell or Bash command is lost, or
the server returns HTTP 2xx with an unreadable receipt, AIO reports the outcome
as unknown and retires that session without resubmitting the command. Check the
command's outputs before running it again. Files in persistent thread mounts
remain available after a container replacement. Process memory and files held
only inside the old container are lost.

The instance recovery API is currently implemented by AIO. Other providers
continue to use their existing acquisition, release and provider-specific
reconnection behavior.

See the [Sandbox Configuration Guide](../../backend/docs/CONFIGURATION.md#sandbox) to configure your preferred mode. For absolute skills paths and custom directory mappings on Linux, macOS, Windows, WSL, or a Docker Gateway, see [Skills and sandbox paths](../../backend/docs/CONFIGURATION.md#skills-and-sandbox-paths).

Managed async runs on providers whose catalog capability declares
`supports_prewarm` (currently the built-in `aio` and `vefaas` providers) can opt
into bounded sandbox prewarming to overlap startup with the first model call.
Direct SDK graphs keep lazy acquisition. It defaults off; see the guide and
[sandbox benchmarks](../../backend/scripts/benchmark/sandbox/README.md) before enabling it on a shared host.

Remote directory listings report traversal failures (for example, unreadable
directories) as incomplete results, even when no entries were returned. A
missing start path is reported separately as “Directory not found.”

The optional [Tenki cloud sandbox provider](../../backend/packages/harness/deerflow/community/tenki/README.md)
uses Tenki SDK 1.4.0 or newer. Timed-out commands preserve partial output and
report `Exit Code: 124`; unsuccessful health checks cannot reclaim a warm sandbox.
Health probes tolerate login-shell output around the `ok` line, and failures log
the sandbox ID and probe output before replacing the sandbox.

The optional OpenSandbox provider mirrors generated output files to local thread
storage at turn completion for Gateway previews and downloads; see its
[synchronization limits and failure behavior](../../backend/packages/harness/deerflow/community/opensandbox/README.md#lifecycle-and-contract).
An invalid UTF-8 filename is skipped without blocking other outputs, and
same-size content edits are still copied on release.
Outputs with case- or Unicode-equivalent file or directory names are skipped
before copying, and aliases of existing local paths are rejected, preserving
previous complete copies.
Rebuilding an OpenSandbox for the same user and thread can reuse its logical ID,
and terminal failures affect only the instance that reported them.

OpenSandbox also uploads enabled skills to `skills.container_path`. An explicit
Agent skill list replaces the managed skill directories before tools run; an
empty list exposes no skills there. Switching Agents in the same thread
refreshes the managed view. It does not delete files already copied to the
workspace.

The optional [boxd provider](../../backend/packages/harness/deerflow/community/boxd_sandbox/README.md)
runs each user/thread scope in an isolated boxd machine. A new machine receives
the thread's files and skills before it is handed out, and release copies
generated outputs back to thread storage with the same alias and path checks.
See its [configuration](../../backend/docs/CONFIGURATION.md#sandbox).

The optional [BytePlus veFaaS Cloud Sandbox provider](../../backend/packages/harness/deerflow/community/vefaas_sandbox/README.md)
runs each user/thread scope in a serverless [BytePlus veFaaS](https://www.byteplus.com/en/product/vefaas?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow)
AIO sandbox over the veFaaS OpenAPI (`Version=2024-06-06`, SigV4) with no extra
cloud SDK dependency. It supports per-agent skill isolation, optional
thread-scoped TOS mounts or automatic output mirroring on release, speculative
`sandbox.prewarm`, opt-in idle pause/resume, thread-scoped snapshots with
retention pruning, and asynchronous image precaching. Multi-worker gateways
sharing one veFaaS sandbox application should enable `sandbox.ownership.type: redis`.
See the [veFaaS documentation](https://docs.byteplus.com/en/docs/vefaas/what-is-vefaas?utm_campaign=deer_flow&utm_content=deer_flow&utm_medium=devrel&utm_source=OWO&utm_term=deer_flow)
and [provider README](../../backend/packages/harness/deerflow/community/vefaas_sandbox/README.md)
for setup and snapshot retention guidance.

The [sandbox benchmark](../../backend/scripts/benchmark/sandbox/README.md#opensandbox)
also supports OpenSandbox cold acquisition, warm reuse and concurrent scopes,
using the configured service connection and reporting unconfirmed cleanup as a
failed run. Live runs require a disposable OpenSandbox service and runtime home.

BoxLite shutdown rejects late VM registration and keeps its SDK loop open while
in-flight acquisitions finish. If they cannot drain within five seconds,
shutdown fails with resources still owned and can be retried.
Startup-recovered BoxLite VMs use the same private async loop as newly created
VMs for health checks, commands, and shutdown. Recovery skips boxes removed
after discovery without creating replacement VMs.

Successful `read_file` calls treat a JSON document's `error` field as file data,
not a failure of the read tool. This keeps receipts accurate when inspecting
saved API error responses and avoids blocking later reads when the optional
`tool_progress` guard is enabled. Actual read failures and output truncation
still retain their error or partial-result status.

## Kubernetes sandbox Pod resources

With the AIO Kubernetes provisioner, set `provisioner.sandboxResources` in
your Helm values to size the sandbox container in each new Pod. For example,
to raise the memory limit to 4 GiB and the ephemeral storage limit to 2 GiB:

```yaml
provisioner:
  sandboxResources:
    limits:
      memory: 4Gi
      ephemeral-storage: 2Gi
```

Each field can be overridden independently. Helm rejects unknown resource names
in `requests` and `limits` when rendering the chart. For a standalone provisioner,
set the corresponding environment variables on the provisioner container.

| Resource | Request variable | Default request | Limit variable | Default limit |
| --- | --- | --- | --- | --- |
| `cpu` | `SANDBOX_CPU_REQUEST` | `100m` | `SANDBOX_CPU_LIMIT` | `1000m` |
| `memory` | `SANDBOX_MEMORY_REQUEST` | `256Mi` | `SANDBOX_MEMORY_LIMIT` | `1Gi` |
| `ephemeral-storage` | `SANDBOX_EPHEMERAL_STORAGE_REQUEST` | `500Mi` | `SANDBOX_EPHEMERAL_STORAGE_LIMIT` | `500Mi` |

The provisioner checks at startup that each value is a nonnegative Kubernetes
quantity and each request is at most its limit. The separate Helm value
`provisioner.resources` sizes the provisioner container itself.

Provisioner-created sandbox Pods also set `automountServiceAccountToken: false`
and `enableServiceLinks: false`. They receive no ServiceAccount token and no
same-namespace Service environment variables, except that the `kubernetes` master
Service in the `default` namespace is always linked, so `KUBERNETES_SERVICE_HOST`
and `KUBERNETES_SERVICE_PORT` remain. DNS resolution and network reachability are
unchanged. The sandbox container further sets `allowPrivilegeEscalation: false`
and drops all Linux capabilities except `CHOWN`, `FOWNER`, `SETUID`, `SETGID`,
and `DAC_OVERRIDE` — the same compatibility set the local Docker backend uses by
default: `CHOWN`, `SETUID`, and `SETGID` for the AIO image's root entrypoint and
runtime-user handoff, `FOWNER` for the AIO 1.11.x startup `chmod /run/user/1000`,
and `DAC_OVERRIDE` for the root nginx master's gem-owned log writes. The
container still starts as root, and the provisioner has no capability or
container-user opt-out equivalent to `DEER_FLOW_SANDBOX_IMAGE_STARTUP_CAPS` or
`DEER_FLOW_SANDBOX_CONTAINER_USER`. Because `NET_BIND_SERVICE` is dropped, a
sandbox port below 1024 needs the Pod's unprivileged port floor at or below that
port; when the configured port is below 1024 the provisioner sets the safe
`net.ipv4.ip_unprivileged_port_start=0` sysctl on the Pod, so the server can bind
it without the capability, matching Docker's default. A cluster that does not
allow that safe sysctl rejects the Pod; it is in the kubelet's safe list since
Kubernetes 1.22 and needs a kernel that provides it (Linux 4.11+ or a vendor
backport). Ports at or above 1024 add no sysctl, so a secondary low port may fail
if it falls below the runtime's effective `ip_unprivileged_port_start`:
containerd 2.0 defaults that floor to 0 for CRI Pods, while older or differently
configured runtimes may leave it at 1024. These Pods set no `seccompProfile`.
When neither the Pod nor the container specifies a profile, the kubelet requests
`Unconfined`; with `seccompDefault` enabled, it requests `RuntimeDefault`.
`RuntimeDefault` may prevent the AIO Chromium browser from starting. Pod Security
Admission does not choose a profile, but a `restricted` namespace rejects this Pod
because it starts as root, adds capabilities, and sets no `seccompProfile`.
This applies to newly created Pods only, and only after the provisioner is
upgraded, so upgrade the provisioner and recreate an existing sandbox to pick up
the change.

In provisioner-created Pods and the hardened Docker backend, sandboxed code also
cannot open raw sockets or capture packets (`tcpdump` and other
`AF_PACKET`/`SOCK_RAW` code) in the sandbox's network namespace, create device
nodes in its existing mount namespace, or gain privileges through setuid helpers
such as `sudo`. Where unprivileged user namespaces are enabled, a nested user
namespace can still grant namespace-local capabilities: `unshare -Urn` enables
raw sockets in the new network namespace, and `unshare -Ur -m` lets the new mount
namespace call `chroot`.

## Kubernetes sandbox readiness

To start checking the sandbox after one second and repeat every second, set
these Helm values and use a Provisioner image that supports the settings.

```yaml
provisioner:
  sandboxReadinessProbe:
    initialDelaySeconds: 1
    periodSeconds: 1
```

Each field defaults to 5 seconds. For a standalone Provisioner, set the
corresponding environment variables on the Provisioner process.

| Helm field under `provisioner.sandboxReadinessProbe` | Provisioner environment variable | Allowed integer seconds |
| --- | --- | --- |
| `initialDelaySeconds` | `SANDBOX_READINESS_INITIAL_DELAY_SECONDS` | 0 to 2147483647 |
| `periodSeconds` | `SANDBOX_READINESS_PERIOD_SECONDS` | 1 to 2147483647 |

The Gateway waits up to 60 seconds for the sandbox to become reachable,
regardless of these settings. Leave enough time within that window for the
container to start, the readiness probe to succeed, and the Kubernetes Service
to begin routing traffic. If the wait times out, the Gateway initiates cleanup
of the sandbox.

Only new AIO sandbox Pods created by the updated Provisioner use these timings.
The readiness probe still checks `/v1/sandbox` on the sandbox port. Existing Pods,
liveness probes and the Provisioner's own health checks stay unchanged.

## Redis Cluster for shared sandbox ownership

Gateways sharing AIO containers or E2B VMs can store ownership leases in Redis
Cluster. E2B uses the same connection settings for its deployment-wide capacity
ledger. Configure the same cluster and key prefix on every Gateway.

```yaml
sandbox:
  ownership:
    type: redis
    redis_mode: cluster
    redis_url: $DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL
    redis_cluster_nodes:
      - redis-1:6379
      - redis-2:6379
```

Set the seed URL to `redis://host:port/0` or `rediss://user:password@host:port/0`
for TLS and ACL authentication. Percent-encode credentials in the URL. The
extra discovery nodes are optional and share the URL's credentials and TLS
settings. Use `[IPv6]:port` for an IPv6 node. When `redis_url` is omitted,
the first populated variable among `DEER_FLOW_SANDBOX_OWNERSHIP_REDIS_URL`,
`DEER_FLOW_STREAM_BRIDGE_REDIS_URL`, and `REDIS_URL` supplies it. Cluster mode
requires an explicit seed URL from one of these sources and uses database 0.

In cluster mode, the Gateway initializes the sandbox provider on a worker
thread before accepting requests. Startup fails if slot discovery fails. The Gateway needs connectivity
to the addresses the cluster advertises. Lease reads use primaries and each
lease transition runs atomically on the primary holding that sandbox's key.
Restart the Gateway after changing the topology. Standalone Redis remains the
default for `type: redis` and connects lazily. Other Redis-backed components,
including the stream bridge, have their own client configuration.

## Sandbox & File System

AIO runs commands from independent subagents concurrently, including Lark CLI
and skill commands with per-call environment variables. Commands within one
subagent stay ordered, and each environment-bearing call uses a fresh session.
Environment-bearing calls share a per-sandbox Bash admission limit, configured
by `sandbox.environment.AIO_BASH_MAX_SESSIONS` (positive integer, default `50`).
Excess calls wait without creating a session and can be cancelled while waiting;
the slot is retained through session cleanup. This pool is separate from
`MAX_SHELL_SESSIONS`. Docker reuse checks the persisted container environment;
K8s reuse checks the provisioner's Pod-reported Bash capacity. Upgrade the
provisioner with the Gateway: missing capacity metadata blocks admission.
Cancellation remains routed to the running command while scope release or
sandbox close waits for it to finish and clean up.
Scope release waits for in-flight execution and cleanup without a separate drain
deadline. Allow for the remaining command timeout (600 seconds by default), plus
session/transport/recovery/cleanup time when setting operator-facing release
budgets; the HTTP cleanup timeout does not bound the preceding lock wait.

Local `grep` reports file permission and I/O failures as errors rather than
successful empty or partial searches. Binary files and files that disappear
during scanning remain excluded.

AIO sandboxes recycle after an uncertain implicit-shell outcome or session
creation, or when a Bash command's termination and session closure are both
unconfirmed. Confirmed terminal commands remain eligible for warm reuse. The Gateway
waits for all execution and upload holders to finish, including command-session
cleanup. An in-flight session creation alone does not trigger recycling or
interrupt a concurrent run. Before recycling, the Gateway records the container ID or Pod UID under
`{DEER_FLOW_HOME}/sandbox-quarantine`. These records survive failed stops and
Gateway restarts. Gateways sharing AIO containers must share this home in
addition to their ownership store. A new runtime instance can reuse the thread's
sandbox ID; an unverifiable generation fails closed against existing records.
Before recreating a quarantined ID, the Gateway retires its old records only
after the backend confirms that no container or Pod remains, while holding the
normal teardown fences. This also permits recovery when a runtime cannot report
a generation. If a partial deletion leaves a container or a Pod behind, the
Gateway inspects it independently of health checks and Service availability,
then retries cleanup only for a quarantined generation. A replacement generation
keeps its resources. A delete acknowledgement or failed health check is
insufficient to clear the records.
Recovery also clears leftover local proxy and network resources before recreation.

Lark broker provisioning requires confirmed capabilities. Probe failures cannot
select credential mounts or overwrite a known broker requirement. Update the
Gateway and provisioner together: the provisioner reports each Pod's actual
broker mode, and incompatible Pods are replaced through the normal ownership
fences before reuse. Lark commands use that admitted mode.
If an older provisioner omits a Pod's broker mode, the Gateway refuses reuse
with an explicit upgrade error and preserves the Pod. An omitted mode is not
evidence that the existing runtime needs replacement.
Capability probes share one request per provisioner and briefly back off after
failure. A Pod mode that contradicts the cache triggers a fresh observation
before replacement. Failed admission after creation uses ownership-fenced cleanup.
A create request whose lark provisioning mode conflicts with the provisioner's
current configuration is marked as a capability refresh; the Gateway drops its
cached observation so the next acquire re-probes instead of repeating the
failure until the cache entry expires.
On sandboxes without an attested broker mode, lark-cli
commands fail with an explicit unverified-mode error instead of running
against an unauthenticated profile.

On POSIX, the Gateway requests owner-only permissions (`0600`) when it saves
tool outputs on the host or restores them from shared blob storage. A stricter
umask can remove owner permissions. Existing files reused without a rewrite
keep their current permissions. Windows uses the filesystem ACL.

On Linux shared storage that enforces POSIX permissions, the AIO file API
needs to see files owned by its effective UID. The recommended AIO 1.11.0
image runs that API as UID 1000. If your deployment previously relied on group
access, configure the Gateway that publishes the output and every Gateway
that can restore it to write under the same UID as the reader on the mount.
Prepare existing thread storage for that identity, including directory
traversal and write access. For Docker-outside-of-Docker deployments, preserve
the Gateway's access to its runtime configuration and the Docker socket when
changing its service UID. Verify the mapping by reading a newly externalized
output with the sandbox's `read_file` tool, then repeat after a blob restore.

Host and sandbox outputs use deterministic filenames hashed from the raw tool
call ID and output content. Missing, colliding, or oversized IDs cannot overwrite
different output or make the filename too long; identical output can reuse its path.
Host and remote sandbox persistence failures, including invalid Unicode during filename
hashing, use the configured inline fallback.
`tool_output` character/count budgets, including per-tool overrides, require
non-negative integers; YAML booleans are rejected rather than treated as 0 or 1.
An explicit zero per-tool override disables externalization while preserving
any positive global fallback limit.
Structured JSON tool results follow these budgets, including results mixed with
media; externalization keeps the full JSON available through a file reference.
Superseded `write_file` payload elision is opt-in because enabling it rewrites
earlier model-request prefixes when later file actions supersede a write.
MindIE renders JSON tool results as escaped text, with configured tool exemptions
preserved. Enabled PII redaction scans nested JSON keys and values before rendering.
An unclean shutdown can leave `.tool-output-*.tmp` files in
`tool_output.storage_subdir` (default `.tool-results`) under thread outputs.
Remove leftovers during thread-data maintenance with all Gateway writers stopped,
or when deleting the corresponding inactive thread's data.
When the Gateway writes, restores or removes these files directly in thread
outputs (local containers, or `thread_data_mounts: true`), it does not follow a
symlink at `outputs` or at `tool_output.storage_subdir`, because the sandbox can
create one pointing anywhere on the Gateway host. That output then uses the
inline fallback, and recovery skips it.

Workspace change summaries scan up to 2,000 files by default, in sorted order:
the workspace root first, then outputs. A workspace that alone reaches the limit
leaves outputs unscanned. When a scan is incomplete, files missing from that
partial snapshot are not reported as created or deleted. Changes to files
observed in both snapshots are still reported, and the summary is marked as
truncated; if no change can be established, no summary is recorded.

Output-delivery verification uses these same snapshots. When the pre-run scan
is truncated, genuinely new outputs can be omitted even if the post-run scan
sees them. If no output changes can be established, the run does not fail with
"Artifact delivery incomplete". If the pre-run scan was truncated, its persisted
`run.delivery` receipt records `verification_skipped: "truncated_pre_run_snapshot"`
instead of an output-verification verdict. This distinguishes an incomplete scan
from a complete scan with no produced outputs; it does not prove that no outputs
were produced. Outputs modified and observed in both snapshots still participate
in that check.

`OpenSandboxProvider` preserves its legacy soft cap by default. Set
`overflow_policy: reject` to make `replicas` a process-local hard cap covering
active sandboxes, the warm pool and in-flight create reservations. A full pool
with no warm sandbox to evict raises `SandboxCapacityExceededError` before an
SDK create, with a 30 second retry hint. Failed creates release their
reservations. `burst` is E2B-only: OpenSandbox logs a warning and keeps the
soft cap. This is not a
multi-process quota: use it only when one Gateway process owns the provider and
`replicas` fits the Kubernetes ResourceQuota.

`E2BSandboxProvider` uses `wait` as its default overflow policy. It waits for
`acquire_timeout`, then fails the agent turn. DeerFlow does not retry the turn
automatically. Clients can use the structured error to schedule a retry.

Within one Gateway process, overlapping asynchronous lease requests for the
same user and thread that need a provider acquisition share capacity exhaustion,
capacity service unavailability, and capacity service initialization failures.
Shutdown, unrecognized capacity errors, and failures whose diagnostic details
cannot be copied are handled per request. A request made after a shared
failure can start a fresh acquisition.

Use `burst` with `burst_limit` to permit bounded extra VMs. The `wait` and
`reject` policies use only `replicas`. The `reject` policy can remove one warm
VM before it returns an error.

With in-memory ownership, `replicas` limits one Gateway process. With Redis
ownership, E2B shares one capacity Hash between workers using the same
`sandbox.ownership.key_prefix`; `replicas` (plus a configured burst) is then a
deployment-wide hard limit. Use one unique prefix and the same effective limit
per deployment. To change the limit, stop its Gateways, delete the capacity
Hash, and restart; mismatched workers fail closed.

The Hash counts remote VMs and in-flight creates, repairs interrupted creates
from E2B metadata, grace-protects stale inventory omissions, and blocks new
creates while Redis or initial inventory is unavailable. Run Redis with persistence, non-evicting memory, and HA.

E2B reconciliation renews active VMs with a positive timeout covering its
configured cadence, even when `idle_timeout` is zero or shorter than that
cadence. Warm VMs retain the configured idle-timeout behavior. Expired local
warm entries do not directly free shared capacity: remote inventory must
confirm disappearance through the existing grace period first.
Active renewal completes before release sets the warm timeout, so a concurrent
maintenance pass cannot extend an idle VM's lifetime. Warm-entry cleanup also
preserves ownership acquired by a new request during the sweep.
Ownership heartbeats remain independent of slow E2B timeout requests, preventing
control-plane delays from making active sandbox leases expire.

E2B snapshots `skills.container_path` when the provider starts and includes the
canonical root in its thread identity, warm-pool seed, and remote metadata. A
VM created for a different root is never adopted; reconciliation reaps it after
the configured grace period once no live peer owns it. Restart the Gateway after
changing the root.

E2B acquisition uses a bounded executor. Waiting acquisitions do not use the
default asyncio executor.

When an E2B sandbox expires between conversation turns, its replacement restores
the same user's saved thread files from `workspace`, `uploads`, `outputs`, and
the ACP workspace before tools can use it. Live sandbox reuse does not overwrite
remote files with older saved copies. Restoration failure or an exceeded upload
limit rejects the new sandbox. Transient failures may succeed on a later attempt.
Capacity breaches report the resource tree and exceeded cap: 100 MiB per file,
2,000 files / 512 MiB per tree, and 2,000 files / 512 MiB across the creation pass.
An operator must archive or remove unneeded files from the Gateway's persisted
thread directories to fit those limits before retrying; retrying unchanged data
cannot resolve a capacity breach. Deleting only the remote copies is insufficient.
Other restoration errors identify the resource tree and cause category; Gateway
logs retain the underlying exception for diagnosis.
Recovery requires the Gateway's persisted thread directories to remain available;
files that never synchronized before the VM disappeared cannot be recovered.
The existing release sync saves workspace/output files but does not mirror file
deletions, so saved copies of remotely deleted files can reappear on recreation.

Each E2B mount upload pass accepts at most 512 MiB and 2,000 files. The pass
also has a cooperative 120-second deadline. Thread restoration runs first and
shares these limits with skill projections and configured mounts. The provider
checks the deadline before each mount and during directory preflight. The deadline
stops new file uploads after it expires. It does not interrupt active filesystem
or E2B SDK calls.

An E2B VM keeps its slot until E2B confirms destruction. This rule covers
create and reclaim operations. Discovery can find a VM from another Gateway.
Shutdown closes an unowned discovery client without destroying its VM.
Release stops counting a transition when the VM enters the warm pool.
Shutdown races retry remote cleanup after a transient kill failure.
Reset destroys tracked active and warm E2B VMs. The old provider instance
cannot accept new acquisitions.

DeerFlow doesn't just *talk* about doing things. It has its own computer.

Each task gets its own execution environment with a full filesystem view — skills, workspace, uploads, outputs. The agent reads, writes, and edits files. It can view images and, when configured safely, execute shell commands.

The read-before-write gate ties each read mark to that `read_file` call's result, including custom tools returning multi-message `Command` updates. An unrelated result cannot authorize a write after a failed read or hide a successful read.

`write_file` and `str_replace` reject a standalone elision placeholder as new content. The built-in `str_replace` rejects a placeholder in `new_str` before reading the target file. When read-before-write is enabled, the gate records the refusal as a blocked write so it can elide oversized arguments from later model requests. To remove a placeholder already saved in a file, read the file and use the stored text as `str_replace`'s `old_str`.

For a single `str_replace` edit, use `read_file` on the current version first when read-before-write is enabled. After validating the arguments and path, the built-in tool takes the file lock, reads the file once, checks the read mark, and computes the replacement. If the read mark is missing or stale, read the current version before retrying, even if the old text still matches. The lock serializes writes that share the same sandbox and resolved path in one process. Shell commands, external writers and other processes can still change the file concurrently.

With HarnessGuard syntax blocking enabled, a single edit to a valid Python or JSON file is checked against the complete candidate before writing. Single edits can repair files with existing syntax errors and can clear a JSON file. A single edit can proceed if parsing the original Python or JSON file reaches the parser's recursion limit, or if parsing a Python candidate reaches that limit. If the original JSON passes the syntax check and the candidate reaches the recursion limit, HarnessGuard blocks the edit.

Use one `str_replace` call with `edits` to make several changes to an existing file.

```json
{
  "path": "/mnt/user-data/workspace/settings.py",
  "edits": [
    {"old_str": "timeout = 10", "new_str": "timeout = 30"},
    {"old_str": "retries = 1", "new_str": "retries = 3"}
  ]
}
```

Each anchor must occur exactly once in the original file. Adjacent anchors are allowed. Missing, repeated or overlapping anchors reject the whole batch, and the tool identifies the affected edits by their one-based positions. An empty `new_str` deletes its anchor. Omit top-level `old_str`, `new_str` and `replace_all` when using `edits`.

When read-before-write is enabled, first use `read_file` to inspect the anchors. The tool checks the read mark against the file it opens for editing. Re-read and rebuild the batch if the file changes, including while approval is pending. Approval covers the whole batch. With HarnessGuard syntax blocking enabled, the guard checks the combined result for Python and JSON files whose original syntax is valid. Invalid arguments, a failed read or version check, rejected approval, and failed anchor or syntax checks all stop before writing. A successful batch makes one provider write and follows the provider's existing guarantees for I/O failures and concurrent external writers.

An enabled version or syntax check must match the tool call ID and requested path. A mismatch stops the edit before reading the file and is logged. With read-before-write enabled, a decoding error or a provider read error that reports denied access, an I/O failure, or the read size limit produces the same blocked result for single and batch edits.

An invalid parameter edit keeps the approval pending so you can correct it in the same card. To delete text, use an empty string for `new_str`. With syntax blocking enabled, a batch that would empty a valid JSON document is blocked. A single replacement can still empty the file.

Deeply nested JSON returned by tools, including `read_file`, keeps its original content when result analysis reaches the JSON parser's depth limit. Explicit tool failures remain errors with an unknown category when depth prevents analysis.
Tool-call arguments and clarification options nested past the JSON parser's recursion limit are treated as unusable opaque values instead of aborting the run.

When the local sandbox translates paths in scripts, it keeps the trailing `/` in directory strings such as `/mnt/user-data/outputs/` so scripts can append a filename directly. Reading or downloading the script preserves that slash too.

On Linux and macOS, local sandbox `write_file` replacements and `str_replace` stage complete text before replacing the destination, so write, flush or publication errors retain the previous file. Existing write access is checked; ownership, permission bits, ACLs and extended attributes are transferred before writing staging content. Failure to transfer metadata aborts the save. Successful revisions get a fresh modification time, including empty saves; source-descriptor cleanup errors are warnings and do not change the save result. Files with set-id bits, macOS file flags or content-bound Linux privilege attributes are refused unchanged. Replacement requires parent-directory write access and publishes a new inode; other hard links retain the previous version. Symlinks follow the existing path-validation rules. Append writes, other host platforms (including Windows), shell writes and remote providers keep their existing behavior. This is not a concurrent-writer or power-loss recovery guarantee.

Loop warnings let agents save collected results before their final answer. If the save is blocked by the read-before-write gate, the agent may read the target file and retry the save once. A looping or stopped tool must be replaced by an available alternative; if no permitted save path exists or the retry fails, the final answer includes the collected results and reports that the file was not saved. When `present_files` is available, the warning also asks the agent to present the files it already created in `/mnt/user-data/outputs` before answering, so finished outputs are delivered. Recovery calls still count toward the loop limits, and a hard stop prevents further tool execution.

Ranged `read_file` calls count lines the same way on every sandbox provider: a line ends only at a newline. On AIO, E2B, BoxLite, Tenki, and OpenSandbox, a file with bare carriage returns (such as a saved progress log), form feeds, or Unicode line separators therefore returns the same lines as on the local sandbox, and the `start_line` a truncated read suggests points at the next unread line.

When one line exceeds `read_file_output_max_chars`, the truncation notice gives a call with `start_line=N, end_line=N, start_column=C`. Use both line bounds and follow the returned column until the final page. Columns count Unicode code points from 1 in the single-line range, after the provider removes the line ending. Column 1 behaves like an ordinary single-line read. Later columns return the remaining text without a source line label. A column beyond the line is an error, and an empty line accepts column 1.

If the original notice gives a next `start_line`, use it after finishing the line. If that line is within the original range, keep the original `end_line` when one was specified. To read past the range, omit `end_line` or set a new one. Each page, including its marker, fits the output limit. At small limits, the notice can give just the continuation coordinates or suggest a smaller `start_line`/`end_line` range for ordinary text. If the limit is too small for these instructions, the tool returns a truncation notice. Set the limit to `0` to get all remaining text in one call. Each call reads the file as it exists at that time, so keep the file stable while combining pages.

A full `read_file` returns line endings as stored, and `str_replace` changes only the text it matches: every other byte, line endings included, stays as stored. A file without CRLF, including an LF-only or CR-only file, is matched literally and `new_str` is written as given. In a file that contains CRLF, a CRLF counts as one line break. An `old_str` without `\r\n`, such as one copied from a ranged read (whose lines are joined with `\n`) or typed with `\n`, matches wherever its lines end in CRLF, LF or a mix of both. An `old_str` with `\r\n`, such as one copied from a full read, matches as written or with every line break spelled CRLF, and a leading `\n` may also be the end of a CRLF line. A snippet that mixes `\r\n` and `\n` therefore does not match lines whose endings mix in another way; accepting any mix would make the search quadratic, while every search is linear in the size of the file and of `old_str`. Matches are taken in file order: without `replace_all` only the first one changes, and with it every one does. Each line break in `new_str` is written in the ending of the corresponding line break in the matched text, so an edit that keeps the number of lines keeps every line's ending; extra lines take the ending of the last matched line break, and a match without one takes the ending of its line. A match never splits a CRLF. A line that ends in more than one `\r` before its `\n` matches only as stored, because a ranged read drops all of those `\r`.

On AIO and boxd, `read_file` and `str_replace` read the stored bytes and fail on a file larger than 100 MB, leaving it unchanged. Because such a file can never be read back, the read-before-write check also blocks `write_file` over it. Read or change it with `bash` (`head`, `tail` or `sed -n`).

Local, E2B, boxd, BoxLite and Tenki `read_file` calls decode strictly as UTF-8. A file that is not valid UTF-8 raises instead of returning replacement characters: `read_file` reports the binary-file hint, and `str_replace` refuses the edit without writing, so the original bytes survive. AIO and OpenSandbox report an unreadable-file error string for the same file. AIO, E2B, boxd, OpenSandbox and Tenki report a failed read as a marked result or a raised error, and the local and BoxLite providers raise; `read_file` returns a marked failure as an error result, and `str_replace` stops without writing in every case, so the message cannot overwrite the file or create one. Successful content stays plain text, so a file whose content starts with `Error:` is still edited normally. A remote provider that returns an unmarked `Error: ...` string keeps the older conservative refusal, and `read_file` reports that string as an error result too. A non-append `write_file` accepts up to 80 KiB (81,920 UTF-8 bytes) by default and replaces the target on that first write, so change a larger file in place with `bash` (`sed -i`) or save a copy before rewriting it instead of rebuilding it in chunks.

The local provider enforces the same 100 MB limit on full and ranged reads, including when a file grows during a read. The read-before-write check blocks writes over files that exceed the limit. Use `bash` to read or change such a file.

Concurrent reads and writes to the same file share a gate across synchronous and asynchronous tool calls. Async callers waiting for that gate do not occupy worker threads needed to finish the current read or write. Cancelling a waiting call leaves the current operation running; a call that already started file inspection still waits for that work to finish before releasing its gate.

The built-in `grep` tool searches either one text file or all matching text files below a directory, so an agent can search an uploaded document directly without first broadening the request to the entire uploads directory.
On the local sandbox, `grep(literal=True)` also searches long lines in minified text or single-line JSON, within the existing file-size limit. Case-insensitive literal matching avoids repeated-prefix rescans while preserving Unicode case behavior. Regex searches retain their long-line safety guard. Matched lines show `/mnt/...` virtual paths where `write_file` stored host paths in a code file, spelled as stored and before the line is shortened; the pattern still matches the stored text.

Local regex searches in uploads and workspaces report skipped lines over 2,000 characters, even when shorter lines match. Narrow truncated searches first. For a plain keyword, retry with `literal=True` in the same turn, keeping the path, file filter and case setting. If the retry includes long lines and finishes without truncation or skipped files, it confirms coverage for that search only. Zero matches also show the file and line counts. For a regex, search for a fixed term and verify the original condition on the candidate lines.

Across sandbox providers, returned previews show only the beginning of each matched line (200 characters by default), so a match later in a long line may not appear in the preview. Use the reported path and line number to inspect the source. The `truncated` flag concerns match-count limits, not preview length.
E2B's `glob` filter preserves spaces, quotes, and dollar signs in filename patterns, while wildcard matching and root-relative directory scoping remain unchanged.
E2B `grep` also preserves colons in file and directory names when reporting matching paths and line numbers.
`glob` and `grep` preserve non-LF separator characters, such as vertical tabs and Unicode line separators, inside returned paths on E2B, BoxLite, Tenki, and OpenSandbox; `grep` also preserves them inside matched text.

Remote `ls` excludes ignored descendants before applying its 500-entry listing limit, so dependency and build trees do not crowd out visible files. Explicitly listing an ignored directory still lists its contents; normal depth and output limits remain in effect.

AIO directory listings discard missing shell sessions so the next request can recover.
After a dropped connection, directory listings and persistent shell commands report an
unknown outcome without replaying the operation; later calls use a fresh session.

Current-upload context tolerates malformed attachment metadata: invalid filename
references and files that cannot be checked are skipped individually, while valid
attachments in the same message remain available. Unusable or display-overflowing
file sizes use the existing zero-size display fallback without dropping the file.
Probe errors are logged at debug level. Sizes of 1 TB or more that can be rendered
safely display as `>= 1 TB` to keep the prompt compact; stored byte counts remain
unchanged.

When `uploads.auto_convert_documents: true` is enabled, document parsing runs
outside the Gateway event loop for every file size, including small compressed
Office files. Cancelling an upload waits for its conversion worker before
removing the worker's temporary source. Automatic conversion remains off by default.

Uploaded Markdown outlines recognize ATX heading syntax, clean closing markers with a linear suffix scan, and skip HTML comment blocks and fenced and indented code examples, so hashtags and code comments do not
crowd out real document sections from the agent's heading preview. Indented bold examples are also excluded; PDF-style bold headings with up to three leading spaces remain supported.
Whole-title bold wrappers and adjacent PDF bold spans are cleaned; separate bold
spans joined by ordinary text retain their markers instead of losing only the outer pair.
Split-bold numeric table rows, including parenthesized years, signed values, and
currency-prefixed amounts, are excluded when any block after the section number
is a numeric column, so they do not consume the outline's heading budget.
UTF-8 Markdown files with or without a byte-order mark (BOM) produce the same
outlines and fallback previews, with original line numbers preserved.
Outline titles are limited to 200 characters and fallback previews to 2,000
characters per file, with truncation markers. Full uploaded files remain available
for targeted reads.

Converted upload outlines and previews require matching source and Markdown versions,
including modification timestamps. A detected change to either file invalidates its
previous conversion association, including equal-length edits. Older ownership records
without source timestamps or the Markdown modification timestamp are also rejected;
re-upload the source with `uploads.auto_convert_documents: true` to restore
conversion-backed outlines. Debug logs distinguish these legacy records, which need
re-registration, from a changed file. Files remain available, and unvalidated Markdown
conversions appear as standalone files in the agent's historical listing.
On Windows, `st_ctime_ns` may represent creation time; a same-size rewrite of either
file that restores the original `mtime` can evade validation. Timestamp checks are
conservative metadata validation, not a guarantee of content equality or tamper resistance.

Sandbox image downloads enforce the 20 MiB vision limit while reading, including model-context rereads. Oversized streams stop at the first over-limit chunk. Custom sandbox providers must accept and enforce the `download_file(..., max_bytes=...)` keyword; older implementations fail the image read instead of falling back to an unrestricted download.

Image bytes loaded for a vision-model call are transient: DeerFlow removes the hidden base64 message after the model consumes it so later checkpoints do not keep duplicating that payload.

After each run, DeerFlow records a workspace change summary for the run-owned `workspace` and `outputs` directories. The Web UI shows a compact "files changed" badge on the assistant turn; opening it reveals created, modified, and deleted files with text diffs when safe to display. Uploads are excluded because they are user inputs, not agent-generated changes, and stdio MCP temporary/debug files under the DeerFlow-owned `.mcp/` namespace are excluded because they are process-internal state (like `.git/` and `node_modules/`, any directory named `.mcp` is excluded at any depth). Large, binary, or sensitive-looking files are shown as metadata only.

If a file disappears while being hashed, the scan omits that file and continues
recording the others. A concurrent scratch-file removal therefore does not
discard the whole snapshot or suppress detection of other produced outputs.
This remains a best-effort scan, not an atomic filesystem snapshot.

`present_shared_artifact` publishes another conversation's persisted output using `origin_thread_id + path + sha256`. Same-user, runtime-home-confined reads and writes reject path traversal, symlinks and changed content; an existing destination with different content is retained, while identical concurrent handoffs succeed. Successful handoffs count as run delivery and archive receipts. The current POSIX implementation does not acquire a source sandbox or cross user boundaries.

When you reopen the destination conversation, the Artifacts sidebar restores
files from confirmed handoffs.

Files presented through `present_files` remain part of the thread's artifact state, and the Web UI restores the artifact panel and selected document after a page refresh. The file card lists only the string paths in the call's `filepaths`, so a malformed entry does not hide the valid files. When the backend rejects a call, for example because a path is outside `/mnt/user-data/outputs`, neither the file card nor the artifact panel lists its paths. Long artifact lists scroll within the panel on desktop and in the mobile drawer, keeping every file reachable. When a completed response successfully presents between 2 and 50 files, its final file card also offers one ZIP download. Archive membership comes from the terminal delivery receipt rather than browser-supplied paths, and the ZIP contains the current file versions, which may have changed since the response. The currently selected formal artifact is refreshed once when the run finishes so edits become visible without a manual reload. Existing UTF-8 text artifacts under `/mnt/user-data/outputs` can also be edited and explicitly saved from the panel on Unix and Windows while the thread is idle; saves use content revisions to prevent overwriting agent changes. A delayed background read cannot replace a successfully saved revision in the editor; cancelled preview and full-file reads also abort their HTTP requests. Source previews also recognize extensionless `Dockerfile` and `Makefile` artifacts by their file names. Unknown file types, including names such as `constructor` and `__proto__`, retain the download fallback.

In a narrow artifact panel, the preview controls wrap below the file name.
Draft previews display the full name across as many lines as needed. For saved
files, the open selector wraps long names to fit the screen. Hovering over the
closed selector also reveals the full name of the selected file.

Unsaved artifact edits survive switching chats, workspace pages, or visiting the
home page and returning in the same browser tab. Drafts stay in memory for the
current account until saved or discarded; changing accounts or signing out clears them.
Public showcase visits and unavailable Gateway auth probes retain hidden drafts
until authentication is known. Recovering as another account or confirming logout
clears the retained content.
Refreshing or closing the tab warns while any chat has unsaved edits. Draft file
contents are not stored in browser storage and do not survive a reload.

Artifact content revisions refresh when an output file is atomically replaced,
even if its size and modification time are preserved. Refreshing the preview
then provides the new revision for saving; an older preview still requires a reload.
Regular files over the 2 MiB editing limit use file identity and change metadata
for range validators without hashing the whole file. Conditional byte ranges for
regular files require a matching ETag; date-form `If-Range` requests receive the full current file.
Saving also bounds the existing-file read to 2 MiB plus one detection byte, so a
file that grows or is replaced after the size check is rejected without loading
the entire oversized file into memory.

CSV and TSV artifacts open as tables in the artifact panel and in a separate window. The preview preserves text values (including leading zeros), supports an optional header row, and pages through up to 200 rows and 50 columns from the initial sample. Long or multiline cells can be opened and copied in full. Switch to source to inspect or edit the file; downloads and separate windows use the saved version.

HTML artifact previews resolve relative assets from the artifact directory unless the document contains a real `<base>` element. Base-tag examples in comments or script text do not change that resolution.

With authentication enabled, static resources in the same thread's artifact route
(images, responsive images, classic scripts and CSS, including nested imports)
are fetched by the parent and inlined without weakening the opaque iframe sandbox.
Preparation has resource, byte, CSS-depth and time limits and reports partial
previews. Dynamic JavaScript requests, ES module imports, nested iframes and
navigation remain subject to sandbox restrictions; see the
[frontend preview notes](../../frontend/README.md#development-notes) for the supported
scope and limits.
Optional resource failures, including 401 responses, keep the conversation open
with a partial-preview notice. HTML doctypes and doctype-less rendering modes
are preserved, and CSS references inside inline SVG styles are prepared too.

Markdown report previews in the artifact panel and separate window resolve local
images from the report's own directory and conversation. Both relative paths
such as `./charts/summary.png` and absolute `/mnt/...` paths are supported;
external image URLs keep their existing behavior.

If the sample cuts a CRLF line ending in half, the preview keeps the earlier complete rows and omits the incomplete final record, including when its last field is quoted.

Text artifacts are streamed with HTTP byte-range support. A resumed download
validates its ETag against the file version that supplies its response bytes.
The Web UI initially loads at most 1 MiB, shows the preview size for larger files, and waits for
an explicit **Load full file** action before fetching the remainder or mounting
the full code editor. Editing becomes available once the complete file has loaded;
unsaved-change detection uses the full content, including when reverting edits
or deleting the portion beyond the initial preview. If a reload fails or returns
only a preview, users can still exit editing while retaining their unsaved draft.
Active HTML, XHTML, and SVG artifacts remain forced downloads at the Gateway
boundary.

Artifact previews and downloads preserve literal percent sequences in file names:
`report%20final.md` and `report final.md` remain distinct files. Markdown links
continue to accept URL-encoded paths.

The `write_file` guidance reflects the active model's output token limit, including custom-agent and thinking-mode overrides. For longer documents, the agent is guided to write sections with `append=True`; models without a known limit receive no numeric budget hint.

With `AioSandboxProvider`, shell execution runs inside the sandbox container.
With `LocalSandboxProvider`, the file tools map to per-thread directories.

Docker AIO sandboxes default to their existing open egress behavior for
compatibility. Operators can set `sandbox.network.mode` to `isolated` or
`allowlist`; allowlist mode supports operator-defined domains and an interactive
Human Input card for temporary or sandbox-lifetime HTTP(S) approval. Private,
loopback, link-local, multicast, and cloud metadata addresses remain
unapprovable. Denied hostnames are rejected before DNS resolution.
Runs in `scheduled`, `webhook`, or `autonomous` interaction mode auto-deny
without opening a card. These unattended runs proceed with minimal assumptions
only for low-risk, reversible work; high-risk or irreversible work without
sufficient authorization returns a structured `BLOCKED` result naming the
missing decision, even if the model attempts to ask for clarification.
The trusted sidecar uses a dedicated per-sandbox egress bridge rather than
Docker's shared default bridge, and rejects ambiguous HTTP field names before
forwarding. See
[Sandbox configuration](../../backend/docs/CONFIGURATION.md#sandbox-network-policy)
for runtime requirements and the complete policy model.

`AioSandboxProvider` normally detects thread-data mounts from its backend: local
containers use the mounted gateway directories, while remote/provisioner
sandboxes receive uploaded files through explicit synchronization. Deployments
where both sides are guaranteed to share the same thread user-data directories
can set `sandbox.thread_data_mounts: true` to skip that per-upload sandbox
acquire and sync. Leave the field unset for automatic detection; setting it
incorrectly can make uploaded files unavailable inside the sandbox.

Failed upload commits report the original error even if temporary-file cleanup
also fails, for example because of a Windows sharing violation.
Once the file is published, a temporary-file cleanup failure is logged without
failing the upload; hidden staging files are left for the startup sweep.
If that sweep cannot scan an uploads directory, it logs a warning and preserves
its files while continuing cleanup elsewhere. A directory that disappears
during cleanup is skipped quietly.

Uploads, new skill support files, and new local sandbox paths reject Windows
reserved device names on every platform, including `COM¹`, `LPT²`, the console
aliases `CONIN$` and `CONOUT$`, and names with extensions such as `com³.txt`.
ASCII spaces before the extension do not make a device name portable:
`NUL .txt` and `COM1  .log` are rejected too. Ordinary names such as
`report .txt` are preserved unchanged.
Rename these files before creating or uploading them so the same file tree
remains usable on Windows.

Uploaded filenames matching `.upload-*.part` are rejected because that pattern is
reserved for temporary staging files. Rename such a file before uploading it.
The restriction includes Windows aliases with trailing dots or spaces and
case variants, such as `.upload-notes.part.`, `.upload-notes.part `, and
`.UPLOAD-NOTES.PART`, on every host.
The HTTP check recognizes both `/` and `\` as path separators, including on
Linux, when extracting the basename. The endpoint returns `400` with a rename
hint before publishing any file in a batch containing a reserved name, so the
chat reports the upload error instead
of continuing without the attachment. The SDK validates filenames for the whole
batch before copying any files. New project document names follow the same
restriction, whether defaulted from the source or explicitly supplied on upload
or promotion to the shelf; an older shelf document with a reserved name
remains downloadable but cannot be attached directly. Download it, rename it,
and upload it to the thread. This change does not recover or migrate older
thread uploads that already match the staging pattern.

Upload listings remain available during concurrent cleanup: removed files are
omitted, and if the upload directory disappears or is replaced by a file, the
listing returns any entries already collected. Permission and other operational
errors still surface.

This is the difference between a chatbot with tool access and an agent with an actual execution environment.

```
# Paths inside the sandbox container
/mnt/user-data/
├── uploads/          ← your files
├── workspace/        ← agents' working directory
└── outputs/          ← final deliverables
```

## Building an External Sandbox Provider

External sandbox provider packages can depend on the standalone,
zero-dependency `deerflow-sandbox-api` package (`backend/packages/sandbox-api/`)
instead of `deerflow-harness`. It ships the pure-stdlib `Sandbox` and
`SandboxProvider` contracts, `SkillProjectionPathsProtocol`, `CommandOutput`,
`ReadFailureText`, `validate_extra_env`, `WarmPoolLifecycleMixin`,
`AcquireSerializer`, scope-token identity helpers, and remote `list_dir` /
`glob` / `grep` parsing helpers from one stable top-level module
(`from deerflow_sandbox_api import ...`).

To read active provider options without touching `config.yaml` or importing host
internals, call `get_active_provider_config_view()`, which returns a narrow,
deeply frozen `SandboxProviderConfigView` backed by the host's in-memory binding
both during cold-start provider construction (direct or pre-bound, even inside
an outer `use_provider_config_view(None)`) and after initialization (`repr()` /
`str()` print option keys only so values are not echoed in logs or tracebacks,
while providers read configured values from `view.options`; note that Pydantic
`SecretStr` entries from host config stay `SecretStr` objects and should be
unwrapped with `.get_secret_value()` when needed). When constructing
`SandboxProviderConfigView` directly, option leaf values must be exact
immutable stdlib scalars (including `Decimal`, `UUID`, `date`/`time`/`datetime`
with immutable `timezone`/`ZoneInfo`, `Path`, `re.Pattern`, `range`, `complex`),
scalar `Enum` singletons (treated as immutable), or `SecretStr` / `SecretBytes`,
while mappings, sequences (including `deque` and `array`), sets, and
`bytearray` / `memoryview` buffers are recursively copied into immutable
equivalents and unsupported mutable objects raise `TypeError`. In
offline provider unit tests, bind a synthetic view with
`with use_provider_config_view(view):` (or `use_provider_config_view(None)` to
suppress any host binding) and run the provider's test suite with no DeerFlow
checkout installed.
