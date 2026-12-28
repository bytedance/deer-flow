# OpenSandbox provider (`deerflow/community/opensandbox/`)

General sandbox rules are in the [sandbox guide](../../sandbox/AGENTS.md).

```bash
cd backend && python -m pytest tests -q -k "opensandbox"
```

Validate `use_server_proxy` and `secure_access` at provider startup. Accept
booleans, default missing or null values to `false`, and reject strings and
other types before creating an SDK connection. Validate `resource` and
`resource_requests` the same way: a mapping of non-blank string names to
non-blank string or finite positive numeric quantities, or missing/null/empty
for the SDK default. `thread_workspace` is missing/null (off) or a mapping with
only `size` (required, positive quantity), `storage_class` and `claim_prefix`;
reject anything else at startup. String quantities must parse as positive
Kubernetes quantities. The claim name derives from the sandbox scope token,
never from the raw thread id, so users never share a workspace. Tag each
workspace sandbox with its claim (`deer_flow_workspace` metadata) and terminate
earlier holders of the claim before a create; the Gateway's uploads directory is
authoritative for `uploads`. Test the create request through the real SDK and an
offline HTTPX transport (`_FakeOpenSandboxServer`).

## Deletion

Every remote upload copy (Gateway or channel) and the upload DELETE hold the
thread's upload copy lock, so a replacement can reuse the filename safely.
Upload deletion waits for the scope's in-flight acquire. With a workspace it
is recorded on the host; the next remote removes only recorded names the
Gateway no longer has, so a lost uploads directory erases nothing. A remote
that cannot delete its copy is retired, never reused. Delete retained
workspace files before local thread data and raise on cleanup failure so the
user can retry. Remotes leaving the registry stay counted against the hard cap
until their deletion is confirmed. Only a configured thread workspace can
require provider startup for a cold deletion.

## Command deadlines

- **A command deadline becomes exit code 124 only when execd proves one.** A
  `CommandTimeout` names it outright (execd 1.3.0-rc.2 and later). Otherwise the
  evidence is the `context deadline exceeded` value with no numeric exit code, or
  a signal-only `-1` whose call lasted at least the timeout DeerFlow passed (execd
  `release-1.2.1` reports deadlines that way, see #8367). Partial output is kept.
  Transport errors and earlier signal exits stay unchanged.
- **Deadline tests use execution results.** A `TimeoutError` that only a fake
  raises does not test the contract.

## Agent skill views

Keep eager skill synchronization when the thread's remote is active or its
acquire is in flight. Read the registry and scope serializer together so the
remote cannot be published between the two checks.

`skill_view_signature` names the thread view revision the provider last
installed on a remote; durable batch items pin that revision to share it
(`can_preserve_skill_view`). Clear it before every install and set it only
after the final move succeeds, so a failed or partial install never vouches for
a revision. Sign the view while the upload holds the thread's projection lock,
and publish that captured signature in `_installing_skill_views` under the
registry lock until the install ends, or on acquire until the remote is
registered: a pin taken meanwhile must see what the remote is about to get.
Until it captures, an install records `_NOT_CAPTURED`; it captures after the
pin, so it gets the pinned view. Like the rest of the provider, this assumes one
Gateway process serves a thread: other processes' remotes are not known here.

## Output synchronization

- **Release mirrors the output files to the host before it parks the client.**
  It holds the same scope serializer as acquire and keeps the active entry during
  the transfer, so reuse and warm reaping cannot overlap it. A client that was
  invalidated or untracked during synchronization is never returned to the pool.
- **The listing is NUL-framed and base64-encoded**, because the event stream is
  line-oriented. The pipeline reports the exit status of every stage, and a
  truncated listing fails closed. Decode each file name on its own, so one
  invalid name does not block the valid ones.
- **Check the whole listing for alias names before any download.** Two names
  that differ only by case or Unicode normalization collide on some hosts. Skip
  every path below an ambiguous component.
- **Publish through an exclusively created temporary file and an atomic
  replace.** Reject path traversal and an existing linked destination.
- **Synchronization is best effort.** A failure keeps the previous complete
  copy, and a file deleted in the sandbox stays on the host.
