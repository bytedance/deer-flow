# Host tool-output publication

Host and sandbox outputs share a filename helper whose fixed-length SHA-256
suffix hashes the raw call ID and UTF-8 content with an explicit ID-length
boundary. Repeating the same call ID and content reuses one path; changed content
or distinct raw IDs use distinct paths, including missing IDs and IDs that would
collide after sanitization. Provider IDs never appear directly in filenames.

For host storage and non-mounted sandboxes, filename hashing stays inside the
write failure boundary. Invalid UTF-8 text or call IDs return `None` before
file publication, allowing the tool wrappers to use the configured inline fallback.

`_externalize` and blob recovery create a unique sibling `.tool-output-*.tmp`
with exclusive creation and mode `0o600`. On POSIX, only the owner gets read
and write permission, even with a permissive umask. The process umask can
restrict this further. Both the directory descriptor and path fallback use
the same opener. Windows access is governed by the filesystem ACL.

Initial publication uses `newline=""` so the file holds exactly the bytes of
the stamped blob ref on every platform. Windows text mode would write CRLF,
and restore discards a file whose size or digest does not match. Blob recovery
writes in binary mode, flushes, fsyncs and closes the file before replacement.
Digest-matching local files are reused without changing their permissions.

The writer closes its file before atomically replacing the deterministic final
path. Concurrent publishers of identical output can safely reuse that path;
different output retains its own path. Ownership starts only after exclusive
creation succeeds: a collision or creation failure must not remove another
writer's pending file. An observed `OSError` or `UnicodeEncodeError` cleans only
this invocation's temp and leaves previously published content intact.

When blob storage is enabled, blob publication follows host publication. If the
blob encoding or write fails, that message uses the safety-limited inline fallback and does
not advertise the host path. It also must not unlink the deterministic final
path: a concurrent publisher may already have replaced it and durably
checkpointed that content. Remove published files only as part of inactive
thread-data maintenance.

## Sandbox-owned storage directory

A mounted sandbox can replace `outputs` or `outputs/<storage_subdir>` with a
symlink to any path on the Gateway host. On POSIX, `_StorageDir` opens both
directory levels with `O_NOFOLLOW` and names every file relative to that
descriptor, so a link planted after the check cannot redirect the operation.
The handle is search-only (`O_PATH` on Linux, `O_SEARCH` on macOS), so an
outputs directory with write and search permission but no read permission
(mode `0300`) still works, as it does for path-based writes.

- Publication: a refused link makes `_externalize` return `None` (inline
  fallback).
- Recovery: the restore path stays anchored at the thread's own outputs path
  and is never resolved through links. One handle covers inspection, the
  restored write and mismatch cleanup, so a link swapped in while the blob is
  read redirects none of them. A refused directory skips recovery. A link at
  the output file itself is never read; the restored file replaces the link.
  The output name is learnable, so the file is opened with `O_NONBLOCK` and
  read only if it is a regular file. A named pipe planted there does not
  block recovery; it is replaced like a file with the wrong bytes.

Windows has no `dir_fd` support. It refuses links and junctions by path at each
level before creating or using anything below it, which leaves a check-to-use
window there.

## Structured tool results

Standard `type=text` and `type=input_text` blocks (and legacy untyped
`{"text": ...}` dicts) are budgeted into the replacement text. Provider text
blocks (`type=text-plain` documents and `type=output_text`) also count toward
the total budget: short ones stay intact alongside budgeted ordinary text only
when the remaining text still crosses the same thresholds and the combined
output stays within budget, and otherwise all provider text blocks join the
budget together (the first carrier holds the budgeted text with its block type
and metadata, and later carriers with metadata stay in place with empty text).
Media, reasoning and unknown blocks retain their payload and any `text` field.

`type=json` payloads count toward the configured text budget, including results
that also carry media or other non-text blocks. Externalization saves the full
text/JSON rendering and replaces that portion with a synopsis; other blocks stay
in the result for providers that support them. Historical results use the same
configured fallback. Disabled budgets, raised limits and tool exemptions apply
before provider normalization. Pure text/media results without JSON retain their
existing pass-through behavior. On the model-facing copy, non-Anthropic
adapters receive an inline `text-plain` document as a text block (non-inline
`text-plain` blocks downgrade to a resource placeholder), and any `text` key on
an image block is stripped before the image URL checks with a non-empty string
caption split into a following text block; stored results and providers that
accept the native forms keep the original blocks.

## Bash exit marker

The subagent executor prefers an integer `deerflow_tool_meta.exit_code` stamped
by the tool producer (`source: tool_return`), so command output that prints an
exit marker cannot override the provider's execution result. Older checkpoints
and plain-string providers retain the fallback: a trailing `Exit Code: N` or a
whole-output `Command exited with code N`, then metadata/native status when no
marker exists. A model-visible rewrite of a `bash`/`bash_tool` result keeps the
original trailing marker last for this compatibility path: the preview
re-appends it after the `Access:`
footer, and the storage-unavailable fallback reserves it from `max_chars` like
sandbox truncation. The local marker regex mirrors
`sandbox.tools._BASH_EXIT_MARKER_TAIL_RE` and a test pins them together. The
persisted output is the original bytes; other tools are not rewritten.

## Unclean shutdown

SIGKILL, OOM termination, and host failure bypass exception cleanup and can leave
unique temporary files. There is no automatic stale-temp sweeper. These internal
files are excluded from workspace-change and delivery scans; `keep_recent_writes`
elides model-visible messages and does not prune files.

Remove `.tool-output-*.tmp` leftovers during thread-data maintenance only when all
Gateway processes writing the shared storage are stopped, or when deleting the
corresponding inactive thread's data. Age alone cannot prove a writer is dead,
especially across workers or shared mounts, so publication must not delete other
writers' files based on a TTL.

## Model-bound write elision

`wrap_model_call` can elide successful `write_file` content only in model
requests after a later successful same-path `read_file`, `write_file`, or
`str_replace` (#5328); disk remains the reference. The optimization is disabled
by default because applying it after a later action rewrites an earlier request
prefix and reduces provider prompt-cache reuse (#7319). Explicitly enable
`elide_superseded_writes` to accept that trade-off. `keep_recent_writes`
preserves the newest writes. Use the shared `tool_call_args` helpers
(`pair_tool_call_results` and argument rewriting). Controls:
`elide_superseded_writes` and `superseded_write_min_chars`.

The placeholder is framework-owned text that the model can see in its own
history, so it can be imitated. `write_file` therefore rejects a payload that
*is* the placeholder rendered from `WRITE_ELISION_PLACEHOLDER_TEMPLATE`
(`constants.py`), allowing only surrounding whitespace, instead of writing a
deliverable that is ~200 bytes of placeholder (#7319). The match is
whole-payload on purpose: a substring guard would block legitimate edits to
this repository, whose `constants.py` and docs quote the template verbatim.
Rendering and rejection derive from that one constant so they cannot drift.
The character count must be an ASCII non-negative integer. A document beginning
with the same prefix, including a quoted placeholder followed by more content,
is allowed.

Both sync and async `write_file` calls reject the placeholder before sandbox
initialization, including when the sandbox provider is unavailable.

This rejection applies only to `write_file`; `str_replace` does not validate
`new_str` against the placeholder template.
