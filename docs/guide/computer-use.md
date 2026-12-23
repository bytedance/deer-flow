# Computer Use

DeerFlow includes an optional, per-thread Computer Use sidecar (`computer_use`) that lets the lead agent observe and operate desktop applications through either an external isolated desktop runtime or a local bounded driver. It is disabled by default and installs nothing until an operator opts in.

## Enabling Computer Use

Computer Use requires three deployment prerequisites before any desktop action or session tool is registered:

1. Enable `computer_use.enabled: true` in `config.yaml` and configure a backend (`remote_cua` or `local_cua_driver`).
2. Enable `hitl_approval.enabled: true` and list `computer_session_start` in `hitl_approval.always_ask_tools` (and `computer_install` as well when `computer_use.local_driver.allow_agent_install: true`, and `computer_type_secret` when `computer_use.secrets` is not empty).
3. Run a single Gateway process (`GATEWAY_WORKERS=1`, `WEB_CONCURRENCY` unset or `1`, and `deployment.multi_instance: false`). Desktop sessions and consent leases are process-local.

To avoid an approval prompt on every observation or input step while still requiring explicit human consent to start a session, add the non-consent tools to `hitl_approval.allow_tools`:

```yaml
hitl_approval:
  enabled: true
  always_ask_tools:
    - computer_session_start
    # Add computer_install too when local_driver.allow_agent_install is true.
    # Add computer_type_secret too when computer_use.secrets is not empty.
  allow_tools:
    - computer_setup_status
    - computer_observe
    - computer_click
    - computer_type
    - computer_key
    - computer_scroll
    - computer_drag
    - computer_request_takeover
    - computer_session_close

computer_use:
  enabled: true
  backend: remote_cua
  idle_timeout_seconds: 900
  lease:
    default_ttl_minutes: 15
    max_ttl_minutes: 60
  remote:
    base_url: https://desktop.internal:3211
    token: $CUA_ENV_TOKEN
```

A tool name cannot appear in both `allow_tools` and `always_ask_tools`. When `computer_use.enabled: true` but a prerequisite is missing, DeerFlow registers only the read-only `computer_setup_status` tool so the agent can report what needs to be configured.

### Capability Center panel

**Workspace › Capabilities › Computer use** shows the status the Gateway reports for this deployment, without probing the host:

- **Status**: whether `computer_use.enabled` is true, which desktop runtime is configured, whether the runtime endpoint is set (`remote_cua`) or the pinned `cua-driver` is installed (`local_cua_driver`), and whether desktop sessions can start. Enabled, installed and ready are separate states. For example, an installed driver without `local_driver.apps` is not ready.
- **What still needs attention**: every registration and readiness blocker, in order, such as missing tool approvals, a second Gateway process, an unset `remote.base_url` or an empty app allowlist.
- **macOS permissions**: shown for an installed local driver. The panel reports Accessibility and Screen Recording as *Not checked*, because listing never loads the native driver. Ask the agent to run `computer_setup_status` for a real permission check.
- **Local driver installation**: an **Install cua-driver** button appears only when the Gateway would accept the install. That requires Computer Use enabled with `backend: local_cua_driver`, single-user local mode (`DEER_FLOW_AUTH_DISABLED=1` outside production), a single Gateway process, a platform with a pinned build, no driver installed yet, and an administrator. In auth-disabled mode the local user is an administrator. The button sends one request. The panel shows progress while the Gateway downloads and verifies the pinned wheel, and on failure it shows the reason: refused by configuration, unsupported platform, or download or verification failure. A failed install is never retried automatically. In every other case the panel states why installation is unavailable: Computer Use is disabled, the runtime is remote, the environment is production, the deployment is multi-user, the Gateway runs several processes, or the platform is unsupported. `computer_use.local_driver.allow_agent_install` governs only the agent's `computer_install` tool and does not affect this button.

Custom agents with an explicit `tool_groups` allowlist must include `computer` to receive Computer Use tools. Subagents, bootstrap runs, embedded `DeerFlowClient` runs, and HITL-disabled resume escape runs never receive Computer Use tools.

## Backends

### Remote desktop runtime (`remote_cua`)

`remote_cua` connects over HTTP(S) to an operator-supplied isolated desktop runtime: the [desktop bridge](#desktop-bridge-mit) image you build from this repository, or a third-party runtime such as `cua-spacesd`.

- **Call surface**: DeerFlow calls only `GET /health` and `POST`/`DELETE /mcp` using driver-level tools (`list_windows`, `get_window_state`, `get_desktop_state`, `click`, `type_text`, `press_key`, `scroll`, `drag`).
- **Runtime scope**: `cua-spacesd` itself also exposes `Process` and `Filesystem` services on the same port and bearer token. The shell-less property comes from DeerFlow's call surface rather than the runtime disabling those services; keep the bearer token (`computer_use.remote.token`) strictly on the Gateway and never expose it to users or sandbox code. The desktop bridge forwards only the eight tools above and refuses every other tool and argument.
- **Single-conversation capacity**: One `remote.base_url` endpoint serves at most one active conversation at a time. A second conversation trying to start a session on the same endpoint receives `CAPACITY_EXHAUSTED`.
- **Shared-desktop state warning**: In multi-user deployments, any login session or application state left inside a remote desktop remains visible to the next conversation that acquires that endpoint unless the operator resets the desktop between sessions. Operators should decide whether to dedicate or reset remote desktops before enabling `remote_cua` for multiple users. The desktop bridge resets its application after each conversation by default.
- **Transport security**: Non-loopback plain `http://` URLs are blocked unless `computer_use.remote.allow_insecure_http: true` is explicitly set for a trusted private network.

#### Desktop bridge (MIT)

`docker/desktop-bridge/` builds a remote desktop from MIT and Debian packages only: Firefox ESR on a virtual X display, an accessibility bus, MIT `cua-driver`, and a small bridge that serves the call surface above. It exists for operators who cannot run an FSL-1.1-MIT runtime. DeerFlow publishes no image of it; you build it:

```bash
docker build -t deer-flow/desktop-bridge docker/desktop-bridge
```

Set `CUA_ENV_TOKEN` (or `DESKTOP_BRIDGE_TOKEN`) to 32 or more random characters; the container refuses to start without it. `docker/desktop-bridge/README.md` lists every variable. To try it next to a Compose deployment, put the token in `.env` and add the overlay:

```bash
docker compose --env-file .env -f docker/docker-compose.yaml \
  -f docker/docker-compose.desktop-bridge.yaml up -d --build
```

```yaml
computer_use:
  enabled: true
  backend: remote_cua
  remote:
    base_url: http://desktop-bridge:3211
    token: $CUA_ENV_TOKEN
    allow_insecure_http: true
```

The overlay publishes no port, so only services on the Compose network reach the bridge. The same network lets the desktop's browser reach the other DeerFlow services, so use the overlay for evaluation and the Kubernetes template below, which enforces egress rules, for shared deployments.

What the bridge does between DeerFlow and the driver:

- **Only DeerFlow's tools and arguments.** `cua-driver` serves more than sixty tools, among them `launch_app`, `run_script` and the clipboard. The bridge lists and forwards only the eight tools above, with only the arguments DeerFlow sends, so options such as writing a screenshot to a file stay out of reach. The driver itself listens on loopback behind a token generated at each start.
- **One conversation at a time.** The agent and its viewer share a desktop but use separate driver connections, so viewing the desktop preserves the agent's snapshot tokens. While either connection is reserved, the bridge returns HTTP 503 to other conversations. If the Gateway misses a `DELETE /mcp`, idle cleanup closes the abandoned session after `DESKTOP_BRIDGE_IDLE_SECONDS` (default 4,500 seconds).
- **Foreground input.** Every action is delivered in the foreground, with real pointer and key events. Background delivery under Xvfb accepts only accessibility clicks.
- **Typing into an element.** `computer_type` with an `element_index` clicks the element and then types real keys. The accessibility text route reports success in Firefox without changing the field. The text is inserted where the click puts the caret, so select the existing content first when it must be replaced.
- **Reset after each conversation.** When the last session closes, the bridge restarts the application from an empty home directory. If the reset fails or times out, the next request receives HTTP 503. Subsequent requests retry the reset, and the bridge admits a new session only after it succeeds. Set `DESKTOP_RESET_ON_CLOSE=false` to keep profiles and logins.

Limits:

- Linux and X11 only, one application per desktop (`DESKTOP_APP_COMMAND`, default Firefox ESR), no CJK fonts unless you add them in a derived image. The image is about 1.3 GB and idles at about 500 MB of memory with Firefox.
- The image has been exercised natively on arm64 and on x86_64 under QEMU emulation, not on native x86_64 hardware.
- Most actions report `effect: unverifiable` (typing can report `confirmed`), so the agent confirms each one with a new observation.
- An application needs the accessibility bus to expose its tree. Firefox does; for another application check `computer_observe` before you rely on element indices, otherwise the agent works from screenshots and pixels.
- Everything in the container runs as one unprivileged user, so the application can read the bridge's token from the process table. The token guards only this desktop: generate one per desktop and reuse it nowhere else. Firefox also runs without its user-namespace sandbox there, so the container boundary and the network policy are the isolation.
- `cua-driver` calls its HTTP mode a legacy interface. The bridge pins the driver version, and a version bump needs the end-to-end check again.

#### Kubernetes desktop template

DeerFlow ships an unprivileged Kubernetes template for one `remote_cua` desktop. It ships no desktop image: you supply an image that serves the call surface above on one port and runs as a non-root user. DeerFlow never defaults to an FSL-1.1-MIT image such as `cua-spacesd`. If you use one, you obtain and license it yourself. The desktop bridge image is built for the template's defaults: it listens on `3211`, reads `CUA_ENV_TOKEN`, runs as uid `1000` and writes only under `/tmp`. That combination was run with the equivalent Docker restrictions (read-only root, all capabilities dropped, no new privileges) and on a local kind cluster with both renderings of the template.

The template renders four objects:

| Object | What it enforces |
| --- | --- |
| Deployment (1 replica, `Recreate`) | `runAsNonRoot` with a non-zero uid/gid, `allowPrivilegeEscalation: false`, all capabilities dropped, seccomp `RuntimeDefault`, `readOnlyRootFilesystem: true` with an `emptyDir` per writable path and a memory-backed `/dev/shm`, CPU/memory/ephemeral-storage requests and limits, `automountServiceAccountToken: false`, no service links, no host network, PID, IPC or `hostPath` |
| Service | The desktop's MCP port (default `3211`), `ClusterIP` by default |
| Egress NetworkPolicy | DNS on port 53 to the cluster DNS Pods, then any public address. Blocks `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, `169.254.0.0/16` (including the `169.254.169.254` metadata service), `127.0.0.0/8`, `fc00::/7`, `fe80::/10`, `::1/128`, the same IPv4 ranges under the NAT64 prefix `64:ff9b::/96`, plus any extra CIDRs you configure |
| Ingress NetworkPolicy | Only the Gateway Pods (or CIDRs you list for an out-of-cluster Gateway), and only on the MCP port |

The NetworkPolicies are always rendered and cannot be disabled, because a browser on the desktop would otherwise reach cluster-internal services and cloud credentials. They take effect only on a CNI that enforces NetworkPolicy, such as Calico or Cilium, so verify that your cluster's CNI enforces them before you rely on the isolation. Some CNIs that enforce NetworkPolicy, kind's kindnet among them, do not police traffic from a Pod to its own node, so the desktop can still reach that node's kubelet, an API server on the same node and any other listener there. Test egress from the desktop Pod itself; on such a CNI, keep the desktop off control-plane nodes (the chart's `computerUse.desktop.nodeSelector` and `affinity`; add the same to manifests rendered by `desktop.py`), or use a CNI that also polices host-bound traffic. Add your cluster's Pod and Service CIDRs to the extra blocked list when they lie outside the built-in ranges. Also add the node addresses when they are public, because the desktop could otherwise reach NodePort Services such as the sandbox Pods, and add a custom NAT64 prefix if your IPv6-only cluster uses one. When the nodes run NodeLocal DNSCache, add its address (for example `169.254.20.10/32`) to the DNS CIDRs, because the link-local block covers it otherwise.

The desktop requires a bearer token. Store it under `CUA_ENV_TOKEN` in the Secret the Gateway already loads, so `computer_use.remote.token: $CUA_ENV_TOKEN` and the desktop share one value. The token is injected into the container as `CUA_ENV_TOKEN`; change the variable name if your image reads another one.

**Helm.** Enable `computerUse.desktop` in your values. When the template is enabled, the render fails unless `image` is set and the token is available from `secrets`, `existingSecret` or `computerUse.desktop.token.secretName`:

```yaml
secrets:
  CUA_ENV_TOKEN: "<random token>"
computerUse:
  desktop:
    enabled: true
    image: registry.example.com/my-desktop:1.0   # required, operator-supplied
    writablePaths: [/tmp, /var/tmp, /run, /home/desktop]   # add the image's HOME
    networkPolicy:
      extraBlockedCIDRs: [203.0.113.0/24]   # e.g. a public-range Pod CIDR
```

`deploy/helm/deer-flow/values.yaml` documents every value, and `helm install` prints the Gateway configuration in its notes.

**Without Helm.** The provisioner image carries the same template as `desktop.py`, configured through `DESKTOP_*` environment variables (documented in `docker/provisioner/README.md`). Run it in the provisioner container, which already has `K8S_NAMESPACE`, then validate the result against the API server before you apply it. `kubectl apply` keeps going after one object fails, so a rejected NetworkPolicy would otherwise leave the desktop running unisolated:

```bash
docker exec -e DESKTOP_IMAGE=registry.example.com/my-desktop:1.0 \
  -e DESKTOP_TOKEN_SECRET=deer-flow-desktop-token \
  deer-flow-provisioner python desktop.py > desktop.yaml
kubectl apply --dry-run=server -f desktop.yaml && kubectl apply -f desktop.yaml
```

In this setup the Gateway usually runs in Docker Compose, outside the cluster, so it cannot resolve the in-cluster Service name and its Pods carry no Gateway label. Set `DESKTOP_SERVICE_TYPE=NodePort` and list in `DESKTOP_INGRESS_CIDRS` the source addresses the desktop sees. With the default `externalTrafficPolicy: Cluster` those are node addresses, because kube-proxy rewrites the source. Then point `base_url` at `http://<NODE_HOST>:<nodePort>`.

**Connect the Gateway.** Point `remote_cua` at the Service. The traffic is plain HTTP inside the cluster, and only the Gateway can reach the port, so set `allow_insecure_http: true`. Leave it unset when your image terminates TLS, and use `https://` instead:

```yaml
computer_use:
  enabled: true
  backend: remote_cua
  remote:
    base_url: http://<release>-deer-flow-desktop.<namespace>.svc.cluster.local:3211
    token: $CUA_ENV_TOKEN
    allow_insecure_http: true
```

The template runs one desktop, so one conversation can use it at a time and the desktop keeps application state between conversations (see the shared-desktop warning above). Restart the Deployment (`kubectl rollout restart deployment/<name>`) to reset the desktop: the writable paths are `emptyDir` volumes, so a new Pod starts clean.

### Local host driver (`local_cua_driver`)

`local_cua_driver` drives applications on the Gateway host through the pinned MIT `cua-driver` runtime and is strictly fail-closed:

- **Single-user local mode only**: Refused in production (`DEER_FLOW_ENV`/`ENVIRONMENT` set to `prod` or `production`), refused whenever authentication is enabled (`DEER_FLOW_AUTH_DISABLED=1` is required), and refused in multi-worker / multi-instance deployments. Caller identity or admin role never relaxes this gate.
- **Installation paths**: Install the pinned `cua-driver` wheel from the [Capability Center panel](#capability-center-panel) (which calls `POST /api/capabilities/installations` with `plugin_id: "computer-use"`), through that API directly, or by approving `computer_install` when `local_driver.allow_agent_install: true`.
- **Offline / air-gapped installation**: Set `DEER_FLOW_CUA_DRIVER_WHEEL_PATH` to an absolute path to the pinned wheel file. Offline installation performs no network requests and still verifies the pinned byte size and SHA-256 digest before extracting.
- **Bounded application allowlist**: Every local session generates a per-session capability manifest (`version: 3`, `launch: false`, `desktop.display: false`) restricted to the `bundle_id` or absolute `executable` entries in `computer_use.local_driver.apps`, launched with `EmbeddedPermissionMode.BOUNDED` (equivalent to `CUA_DRIVER_PERMISSION_MODE=bounded`).
- **Telemetry**: The embedded driver child process is started with `CUA_DRIVER_RS_TELEMETRY_ENABLED=false`.
- **macOS permissions**: On macOS, grant **Accessibility** and **Screen Recording** permissions to the DeerFlow host process. `computer_setup_status` reports both permission states when the driver is installed; the Capability Center panel does not probe them and shows them as not checked.
- **No remote live stream**: `local_cua_driver` does not expose `/api/threads/{thread_id}/computer/stream`; human takeover uses the host desktop directly.

Do not expose raw `cua-driver mcp` as an MCP server in multi-user deployments: doing so bypasses DeerFlow's consent leases, controller arbitration, and screenshot isolation. Gateway logs a warning when raw `cua-driver` MCP entries are detected outside single-user local mode.

## Deployment Modes and Example Workflow

### Remote Mode vs. Local Mode

- **Remote mode (`remote_cua`)**: Intended for hosted or Docker Compose deployments where the Gateway controls an operator-provisioned remote desktop runtime over HTTPS. Because one endpoint serves one active conversation at a time and retains application/login state inside the desktop environment, operators should isolate desktops per user or reset desktop state between sessions/users.
- **Local mode (`local_cua_driver`)**: Restricted to single-user, native, unauthenticated deployments (`DEER_FLOW_AUTH_DISABLED=1`, non-production, single Gateway worker) controlling allowlisted applications directly on the Gateway host desktop.

### Example Operational Flow

1. **Start and approve a session**: Ask the agent to edit a document on the remote desktop. The agent calls `computer_session_start`, pausing for explicit human approval of the requested scope (`full`) and TTL lease.
2. **Inspect and act**: Once approved, the agent calls `computer_observe` and targeted `computer_click` / `computer_type` / `computer_key` tools while the user monitors the live stream (`/api/threads/{thread_id}/computer/stream`).
3. **Manual takeover and hand-back**: When the workflow hits a login prompt or MFA challenge, the agent calls `computer_request_takeover`, pausing the run. The user sends `takeover` over the live stream to take desktop control, completes the manual step, sends `release` (returning the controller to `idle`), and replies in chat so the agent re-observes and continues.
4. **End the session**: When editing finishes—or immediately if the user wants to halt automation—the agent calls `computer_session_close` or the user revokes the lease via `DELETE /api/threads/{thread_id}/computer/session`, terminating the stream (`4410`) and stopping all desktop input.

## Tools, Leases, and Takeover

Issue one `computer_*` tool call at a time; concurrent calls in the same turn receive `CONTROLLER_BUSY`.

| Tool | Risk tier | Purpose |
| --- | --- | --- |
| `computer_setup_status` | Read-only | Inspect configuration, blockers, driver installation, macOS permissions, and active session status |
| `computer_session_start` | Consent (`always_ask_tools`) | Request a human-approved time-bounded lease (`full` or `observe_only`) |
| `computer_install` | Consent (`always_ask_tools`, optional) | Install the pinned local `cua-driver` wheel in single-user local mode |
| `computer_observe` | Read / transient capture | List on-screen windows or inspect one window's accessibility tree and optional screenshot |
| `computer_click` | Act (`full` lease) | Click an element by `element_index` or pixel coordinates `(x, y)` |
| `computer_type` | Act (`full` lease) | Type text into an element or focused window (never passwords or secrets) |
| `computer_type_secret` | Consent (`always_ask_tools`, optional) + Act (`full` lease) | Type an operator-configured secret by reference name (`secret_ref`); registered only when `computer_use.secrets` is not empty |
| `computer_key` | Act (`full` lease) | Send a key press with optional `cmd`/`ctrl`/`alt`/`shift` modifiers |
| `computer_scroll` | Act (`full` lease) | Scroll a window, element, or coordinate |
| `computer_drag` | Act (`full` lease) | Drag between pixel coordinates (requires a screenshot snapshot) |
| `computer_request_takeover` | Handoff | Pause the run and ask the user to complete a manual step (such as login, MFA, or CAPTCHA) |
| `computer_session_close` | Lifecycle | Close the active desktop session immediately (idempotent) |

### Typing secrets

`computer_type_secret(snapshot_id, secret_ref, element_index?)` types a static credential, such as a service-account password, by reference. The value stays out of the tool arguments and result. Later observations or screenshots may reveal it, so use a password field. The operator maps reference names to environment variable names.

```yaml
hitl_approval:
  always_ask_tools:
    - computer_session_start
    - computer_type_secret

computer_use:
  secrets:
    crm_password: CRM_DESKTOP_PASSWORD   # bare variable name, never $CRM_DESKTOP_PASSWORD
```

- **Configuration holds names, not values.** Write the bare variable name. `$NAME` would make the config loader substitute the value into the in-memory configuration; values that are not valid variable names are rejected without being echoed, but a value that happens to look like a variable name cannot be detected, so always write the bare name. Set the variable in the Gateway environment; it is read each time the tool runs, so rotating it needs no config edit.
- **Approval every time.** While `computer_use.secrets` is not empty, `computer_type_secret` must be in `hitl_approval.always_ask_tools`, or DeerFlow registers only `computer_setup_status`. The approval card shows the tool arguments, which are the reference name, `snapshot_id` and the target `element_index`; it never shows the value. The tool description lists the configured reference names so the model can choose one.
- **Same checks as `computer_type`.** The call needs an active `full` lease, the agent controller, and the current window snapshot. The environment variable is read only after those checks pass and is passed directly to the backend's existing type path.
- **Where the value never appears**: tool arguments, the approval card, guardrail input, the `ToolMessage` (it carries only `status`, `effect` and `snapshot_id`), checkpoints, the run journal, LangSmith/Langfuse/Monocle traces and DeerFlow logs. An unexpected backend failure is logged by exception type only.
- **Errors name only the reference.** An unknown reference returns `SECRET_REF_UNKNOWN`. An unset or empty variable, a value longer than 2000 characters, or a value containing a control character returns `SECRET_UNAVAILABLE`. Neither message names the variable or includes the value. Control characters are refused because a trailing newline, common in values loaded from files or Kubernetes secrets, would press Enter and submit the form early; strip it from the variable.
- **The value does leave DeerFlow towards the desktop runtime.** It travels in the `type_text` request to the backend (`remote_cua` sends it over HTTP(S) to the operator's runtime), and the runtime or the target application may handle it however they do. Use HTTPS and trust the runtime as you would any host that receives the credential.

**Limitation: the approval card cannot show the target field.** The card shows `element_index`, not which application or field that index is, because accessibility text never leaves process memory. A malicious page could steer the agent into typing the secret into a search or chat box, and the desktop can also change while approval is pending without invalidating the snapshot. Before approving, confirm the target on the desktop itself: on the host for `local_cua_driver`, or for `remote_cua` in the thread's **Desktop** panel (see [Controller arbitration and human takeover](#controller-arbitration-and-human-takeover)). Reject the call when you cannot confirm the target.

**Limitation: later observations.** After the value is typed, the desktop itself may display it. DeerFlow replaces exact occurrences of every currently configured secret value in accessibility-tree text with `[redacted secret]` before an observation is stored or shown to the model. This does not cover:

- screenshots: a plain text field renders the value in pixels, and a screenshot is sent to the model when `include_screenshot` is true. Secure password fields normally render bullets and do not expose their value in the accessibility tree;
- partial, reformatted, or escaped renderings, such as a field that shows only part of the value or an application that echoes it with different characters;
- values whose environment variable was changed or unset after typing, because redaction uses the current values.

Type secrets only into password fields, and avoid screenshots of a plain text field that holds a secret. Very short values make redaction replace unrelated text too. When these limits are unacceptable, use `computer_request_takeover` and let the user type the credential.

### Consent leases and revocation

Every lease defaults to `computer_use.lease.default_ttl_minutes` (15 minutes) and is hard-capped at `computer_use.lease.max_ttl_minutes` (60 minutes), including edits made on the approval card. A session ends through five paths:

1. Lease TTL or idle timeout (`idle_timeout_seconds`) expires.
2. The agent calls `computer_session_close`.
3. The user revokes the session via `DELETE /api/threads/{thread_id}/computer/session`.
4. The thread is deleted (`DELETE /api/threads/{thread_id}`).
5. Gateway shuts down.

### Controller arbitration and human takeover

Each session tracks a single controller (`idle`, `agent`, or `human`) and a monotonic snapshot `epoch`:

- `agent` control is held only during a single `computer_*` tool call, so the desktop returns to `idle` while waiting for HITL approval or model reasoning.
- While `human` holds control via `/computer/stream`, any agent observation or action fails with `CONTROLLER_BUSY`.
- Calling `computer_request_takeover` pauses the run via `human_input_request` (`goto=END`), records the takeover request, and bumps `epoch` so prior snapshots become stale (`STALE_SNAPSHOT`). The takeover request clears when the user replies to start the next turn, takes control over WebSocket, or closes the session.
- Releasing human control (or disconnecting the WebSocket) returns the controller to `idle` (never directly to `agent`) and bumps `epoch`, requiring a fresh `computer_observe` before the next action.
- If a desktop write action (`computer_click`, `computer_type`, `computer_key`, `computer_scroll`, or `computer_drag`) times out or loses contact with the backend, the session bumps `epoch` to invalidate the snapshot and returns `outcome_unknown: true`, requiring a fresh `computer_observe` before deciding whether to retry.

`computer_request_takeover` pauses the run by emitting a structured `human_input_request` (`source: "computer_takeover"`). WebSocket `takeover` and `release` only hand over and return desktop control state; after completing the manual step, the user still chooses `Done` or sends the next chat reply to trigger the subsequent agent run. If a client does not render a specialized card for that source, the turn still ends with `Waiting for the user to take control of the desktop.` and any normal user reply starts the next turn and clears `takeover_reason`.

#### Live desktop panel and takeover card in the web UI

While a thread has an active desktop session, the conversation ends with a **Desktop** panel. It shows the controller (`Idle`, `Agent is acting`, `You have control`), the remaining lease time, and the live frames from `/computer/stream`. The panel reads `GET /computer/session` only for threads whose messages include Computer Use tools, and it polls every few seconds only while a session is active.

- **Take over and Release** send `takeover` and `release` over the stream. Pointer and keyboard input reach the desktop only while this browser holds human control; before that, clicks and keys on the frame do nothing. A rejected takeover or input shows the reason, for example `CONTROLLER_BUSY` while the agent is in the middle of an action.
- **Input while in control**: clicks (double and triple clicks are sent as one click with a count), right and middle clicks, wheel scrolling, named keys (Return, Tab, Escape, Backspace, arrows, Home, End, Page Up/Down, F1–F12) with modifiers, and printable characters as text. A local paste is typed into the desktop as text, up to 20,000 characters. The frame keeps keyboard focus while you hold control; press **Shift+Esc** to move focus out of the desktop to the **Release** button.
- **Wheel and trackpad scrolling** combines small movements in the same direction. After a pause, only a fraction of a line can carry over, and only if you keep scrolling in that direction.
- **Hiding the panel or leaving the page** closes the stream, and the Gateway returns a human controller to `idle`.
- **End session** calls `DELETE /computer/session` immediately, without a confirmation step, so it works as a stop button.
- **One viewer per session**: a second browser tab on the same session is refused. The panel waits up to 10 seconds for a valid `hello` on each attempt. It backs off between retries and offers **Reconnect** after six unsuccessful retries. When the session ends (`closed` and close code `4410`), the panel stops and disappears.
- **Live view unavailable**: `local_cua_driver` sessions, and sessions with `computer_use.stream.enabled: false`, report `stream_available: false`. The panel then shows *Live view unavailable* with the reason and offers only **End session**; take over on the DeerFlow host desktop directly.

A `computer_takeover` request renders as a takeover card under the step that asked for it. The card shows the agent's reason and offers **Take over**, **Release**, **Done** and **Cancel**. Take over opens the Desktop panel and requests control once the stream is connected. Done and Cancel discard any unsent takeover request. If a takeover is in flight, the card waits for the result and immediately releases any grant. When this browser has control, the card waits for the Gateway to confirm release before submitting the answer and starting the next run. If confirmation fails, check the desktop and try again. When the live view is unavailable, the card for a `local_cua_driver` desktop asks you to finish the step on the host and then choose Done; for a `remote_cua` desktop with the stream disabled, it explains that the desktop cannot be taken over from the browser and suggests Cancel. The side chat panel never attaches to a desktop stream.

## Data Handling and Isolation

- Accessibility text, window titles, application names, raw screenshot bytes, and upstream snapshot IDs stay strictly in process-local session memory. They are never returned in `ToolMessage` content or artifacts, never written to checkpoints, run journals, outputs, or share snapshots.
- `ComputerObservationMiddleware` injects only the current turn's observation text and up to `observation.max_frames` (1 or 2) transient PNG screenshots as a hidden (`hide_from_ui: true`) `HumanMessage` inside the model request.
- Tracing never records that injected message. The LangSmith and Langfuse callbacks drop it from model inputs. Monocle records `message.content` inside the model client, so DeerFlow records no Monocle span for a model call that carries an observation; other model calls are still traced. If the installed `monocle_apptrace` version cannot be guarded, Monocle setup fails while `computer_use.enabled` is true.
- Models without `supports_vision: true` and Codex Responses models (`_llm_type == "codex-responses"`) never capture or receive image blocks; `computer_observe` reports `screenshot: "unavailable_model"`.
- Because `computer_type` arguments are recorded in the tool call (and therefore in checkpoints and approval cards), never type passwords, passkeys, or secrets with `computer_type`. Use `computer_type_secret` with an operator-configured reference (see [Typing secrets](#typing-secrets)), or call `computer_request_takeover`.

## Live Stream Protocol (`/api/threads/{thread_id}/computer/stream`)

Available for `remote_cua` sessions when `computer_use.stream.enabled: true`. At most one viewer may attach to a session at a time (the Gateway refuses a second viewer with close code `4409` before the handshake completes, so browsers see a failed connection rather than the code). Frames are delivered as raw binary PNG bytes without transcoding.

| Direction | Message | Notes |
| --- | --- | --- |
| Server → Client | `{"type": "hello", "backend", "controller", "human_input", "lease_expires_in_seconds", "takeover_requested", "takeover_reason"}` | First message after accept |
| Server → Client | `{"type": "frame_format", "mime": "image/png"}` | Sent before the first frame and if the MIME type changes |
| Server → Client | Binary frame | Raw PNG image bytes from the backend |
| Server → Client | `{"type": "control", "controller": "idle"\|"agent"\|"human", "you": bool}` | Sent on controller state or owner change |
| Server → Client | `{"type": "takeover_requested", "reason": str}` / `{"type": "takeover_cleared"}` | Deduplicated edge-triggered takeover notifications |
| Server → Client | `{"type": "input_rejected", "reason": "CONTROLLER_BUSY"\|"NOT_CONTROLLER"\|"NO_FRAME"\|"INVALID"\|"BACKEND_ERROR"\|"UNSUPPORTED"}` | Rejected takeover or input event |
| Server → Client | `{"type": "closed", "reason": "SESSION_ENDED"}` | Followed by WebSocket close code `4410` |
| Client → Server | `{"type": "takeover"}` / `{"type": "release"}` | Acquire or release human control |
| Client → Server | `{"type": "click", "nx": 0..1, "ny": 0..1, "button": "left"\|"right"\|"middle", "count": 1..3}` | Normalized against the latest frame dimensions |
| Client → Server | `{"type": "scroll", "nx": 0..1, "ny": 0..1, "direction": "up"\|"down"\|"left"\|"right", "amount": 1..20}` | Normalized against the latest frame dimensions |
| Client → Server | `{"type": "key", "key": "<1..32 chars>", "modifiers": ["cmd"\|"ctrl"\|"alt"\|"shift", ...]}` | Sent while holding human control |
| Client → Server | `{"type": "text", "text": "<1..2000 chars>"}` | Sent while holding human control; never logged or persisted |

Session status and immediate user revocation are also exposed over HTTP:

- `GET /api/threads/{thread_id}/computer/session` — returns active session metadata without exposing screen content or runtime credentials.
- `DELETE /api/threads/{thread_id}/computer/session` — immediately closes any active desktop session for that thread.

## Licences and Packaging Policy

| Component | Licence | DeerFlow policy |
| --- | --- | --- |
| `cua-driver` (Rust binary and Python SDK) | MIT | Optional. Downloaded on demand from PyPI at a pinned version with a pinned SHA-256; never bundled into DeerFlow packages or images. The desktop bridge image, which only an operator builds, installs the same pin. |
| Desktop bridge (`docker/desktop-bridge/`) | DeerFlow's own code, MIT | Optional and never published as an image. Its image adds Debian packages that run as separate programs: Xvfb, D-Bus, AT-SPI (LGPL-2.1), Openbox (GPL-2.0), Firefox ESR (MPL-2.0). None is FSL or AGPL. |
| `cua-spacesd`, `cua-relay`, `cua-spaces*`, `cua-media-*`, the Spaces viewer | FSL-1.1-MIT (source-available, not open source) | Never vendored, installed or redistributed by DeerFlow. An operator may supply it as an external runtime; DeerFlow only speaks HTTP to it. |
| `cua-perception` model assets (OmniParser, AGPL-3.0-only), `libs/python/som` / `cua-som` (AGPL-3.0-or-later) | AGPL-3.0 | Excluded. DeerFlow never calls `install_extension` or `parse_visual_regions`, and no such package is in the lockfile or images. |

`cua-sandbox` is not used (it pins `grpcio==1.78.0`, which conflicts with the `1.81.1` version locked in this repository), so the `remote_cua` backend communicates directly over `httpx`.
