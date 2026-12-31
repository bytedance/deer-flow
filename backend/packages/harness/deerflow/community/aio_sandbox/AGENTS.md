# AIO sandbox provider (`deerflow/community/aio_sandbox/`)

AIO manages sandbox lifecycles and commands on local Docker and Apple Container
or remote Pods via the provisioner. See the [sandbox guide](../../sandbox/AGENTS.md).

## Verify

```bash
cd backend
python -m pytest tests -q -k "aio_sandbox or sandbox_quarantine or remote_sandbox or provisioner or lark_broker"
make test-blocking-io
```

## Ownership across Gateways (`deerflow.sandbox.ownership`)

- **Ownership controls reaping.** Check authorization separately.
- **Fail closed** if the store cannot confirm ownership or release.
- **Hold the delete marker throughout teardown** to block peer adoption.
  Promote the existing record on adoption. Keep active and warm states exclusive.
- **Leases exclude peers.** Within a process, recheck the teardown reservation
  and acquire epoch after every store call.
- **Renew independently of `idle_timeout`.** Distinguish lapsed leases from
  leases lost to peers.
- **Use `memory` only for one instance.** Gateways sharing containers must
  share both the ownership store and `DEER_FLOW_HOME` for quarantine records.
- **Keep `get()` free of storage I/O.** It runs on hot paths.

## Absence, quarantine and reuse

- **For remote cold adoption**, probe the endpoint, take ownership, then
  recheck Pod UID, readiness and Service binding before publishing the client.
- **Discovery and enumeration stay read-only** even on policy or network mismatch.
- **Retire records only on confirmed absence.** An accepted DELETE, empty
  discovery or stopped container is insufficient. Raise on probe failure.
  Check Pod presence separately because a missing Service also returns 404.
- **Fence unknown generations.** Bind quarantine to the container ID or Pod UID.
  Keep it across failed stops, lease expiry and Gateway restarts.
- **Implicit-shell fences last for the container's lifetime**, even after a
  successful recovery session. Recycle it once all executions release it.
- **Release a port only after ruling out creation and matching the reservation
  token.** The restricted-mode proxy may own it despite CLI failure. A stale
  token could free a successor's port.
- **Cache only successful broker probes.** A failed deployment probe leaves
  capability unknown. Trust a running Pod's attested mode and preserve a live
  peer's Pod on policy changes.
- **Keep network I/O and slow cleanup outside locks.**

## Commands

- **The two transports have different stdin.** The persistent shell is a PTY. A
  fresh `bash` call is a pipe that stays open, so it is prefixed with
  `exec < /dev/null` to give the command an immediate EOF. Do not wrap the command
  in a brace group or `eval`: that changes top-level parsing, `PIPESTATUS` and
  `ERR` traps.
- **Never replay commands.** Recycle if polling loses command status or if
  neither termination nor cleanup is confirmed. A terminal result permits reuse.
- **Cleanup markers support cooperative cleanup.** They do not isolate hostile
  code.
- **Cleanup interrupts the marked process groups before it terminates them.**
  The shell exported the marker itself, so its own environ lacks it; killing
  only the children first lets it run the rest of the command.
- **Broker logs carry argument count, exit code and duration**, never argument
  values.
- **`read_file` returns content or a marked `ReadFailureText`.** A missing
  file is expected when a write probes first, and is logged at debug. The
  failure text is a `str` subclass and the provider declares
  `marks_read_failures`, so `str_replace` returns it without writing and a
  successful read stays plain text even when the content starts with `Error:`.
  Only a file over the download limit raises `EFBIG`; the
  read-before-write gate blocks on it instead of failing open, because no read
  can ever mark that file.
- **`read_file` reads the download route, not `/v1/file/read`.** That route
  turns every line ending into `\n` and splits ranges at a bare `\r` too, so
  `str_replace` would write a CRLF file back as LF.

## Restricted network mode

- **The sandbox stays on an internal network**, and a per-sandbox sidecar handles
  egress. Reject a host that the policy denies before any DNS lookup.
- **An approval never replays a tool call.** Subagent and non-interactive runs
  deny without asking.
- **Denial recording is bounded and best effort.** The sidecar's only writable
  space is a 16 MiB tmpfs, and a sandbox can deny unlimited unique hosts, so
  superseded and resolved events are pruned inside the recording transaction.
  Retention orders resolved rows by when the decision was applied and reserves
  room for pending approvals. A surfaced undecided row is a card the user is
  looking at and survives pruning, and a policy-database failure still returns
  a denial rather than closing the connection.
- **Only the provider replaces runtimes**, under local teardown reservations and
  the cross-instance lease. Destroy the sandbox, sidecar and both networks together.

## Shutdown

- **`shutdown()` closes admission first and never reopens it**, also when a failed
  teardown leaves it retryable. A refused create rolls back its container.
- **Under the Gateway the provider installs no SIGTERM or SIGINT handler.** The
  handler would destroy every sandbox on the event-loop thread before the run
  drain. The lifespan hook shuts the provider down after the drain. The signal
  handlers remain for hosts without a lifespan, such as the embedded client.
- **Build the readiness client off the event loop**, and close a client that
  arrives after the caller was cancelled.
