# Runtime (`deerflow/runtime/`)

Owns run admission/worker, memory and Redis stream bridges, checkpoints, event
store/journal, and server-installed run capabilities. See
[runtime details](../../../../docs/runtime-guidance-details.md),
[run event stream](../../../../docs/RUN_EVENT_STREAM.md),
[streaming](../../../../docs/STREAMING.md), and
[checkpoint retention](../../../../docs/checkpoint-retention-contract.md).

## Verify

```bash
cd backend
python -m pytest tests -q -k "run or stream or checkpoint or event_store or journal"
make test-blocking-io
```

## Streams and reconnect

- A replay gap is not run completion: report the gap and reload state.
- Treat reconnect cursors as untrusted input; reject malformed values.
- Redis END is one Lua transaction: validate producer token, detect END, append.
  Seal retained streams before deleting expired tracking so every reader can
  finish. An untracked producer may still be writing.
  Restart all Gateways together when stream mode changes.
- Subscribers and caches own copies; one consumer must not mutate another's data.
- Keep registry locks short; heartbeats share them.
- Preserve subgraph namespaces; root-only SDK consumers ignore namespaced frames.
- **Memory close is a generation fence.** Reject writes at entry and under the
  Condition. Check retired/ended before allocating IDs or appending; rejected
  writes consume no sequence. END is idempotent. Retired readers retain their
  gap while later runs drain. Overlapping closes keep the fence until all
  drains exit, including cancellation; a new generation starts after close
  returns. Redis fences publish/end and checks subscribe around cursor lookup.

## Checkpoints

- Freeze channel mode per process. Full readers reject delta state.
- Use `CheckpointStateAccessor` with the effective thread schema. Preserve mode, parentage and pending writes.
- If snapshots fail, the first values frame sets the replay baseline. Only later message IDs guide LLM error fallback.
- Delta resume and rollback rewrite the head. Reject missing tuples or pending sends first.
- Redis history purges cover v1 and v2 defaults. Operators migrate custom namespaces.
- `RunOwnedSaver` checks each write. Use one PostgreSQL URL and schema.
  Lock the run row in the checkpoint transaction before checking lease expiry
  via `clock_timestamp()`. Hold the source saver lock on single connections.
- Keep runs active through duration writes. Rollback after `interrupted` needs a matching request and live lease.
  Fence post-commit goal cleanup and interrupted titles by the new `checkpoint_write` reservation's run identity.
- Only top-level Gateway `task` writers in the app's SQLite file can close.
  Register before writing. On clean stream exit, seal and drain calls and commits while registered.
  Check acknowledged counts. Keep [guards](../../../../../docs/guide/subagents.md#sqlite-writer-guards)
  and inventory digest. Block peers until rollback succeeds.
  Both closure and the standalone inventory must compare complete decoded
  identity keys and values in Python, preserving duplicate top-level keys.
  Clones share a writer. Scope delta keys by allowlist and keep the thread prefix.

## Admission and terminal commit

- Fence terminal writes by owner and lease. Commit approval metadata with
  the pause so immediate resumes can match the request ID.
- Register completion before cleanup awaits; cancellation then remains safe and
  idempotent requests replay the stored result.
- Always finish terminal cleanup of streams, journals and graph references.
- Provider tool-call IDs are not ownership IDs; use server-generated execution
  IDs for registry, polling, cancellation and cleanup.

## Run events and journal

- **`RunJournal` is changed on its owning event loop only.** A recorder failure
  fails open, and a slow recorder must not delay tool state.
- **`run.end` is published by the owning worker, not by a graph callback.** The Journal
  keeps only the latest root output; the worker writes the single `run.end` after the
  terminal commit and Journal drain, mirroring the acknowledged status. A paused run
  publishes nothing until it resumes and settles.
- **Retry a sub-agent event batch only on `RunEventStoreNotCommittedError`.**
  Drain writes before propagating caller cancellation. Signal retry only for
  transient failures that committed no events. An uncertain outcome stops
  history writes to prevent duplicate steps. Close the SQL producer only when
  the final flush confirms all writes.
- **Usage replay may enrich a message, never add or remove one.** A provider can
  report the end of the same model call twice.
- **Event-store mutations of one thread share one fence** (an asyncio lock plus a
  PostgreSQL lock). The fence serializes writers. It does not tell an old run
  incarnation from a new one.
- **The JSONL store is single-process.** It splits on LF only, because Unicode
  line separators inside a field are data. A started mutation drains through
  cancellation. The sequence watermark is saved before a run is deleted, and a
  corrupt watermark fails closed.
- **The in-memory store copies caller-owned content at admission.**
- **Event reads pass the trusted user identity**, and the owner on a `RunRecord`
  matches the durable row.
- **An evidence receipt needs the worker's own final acknowledgement.** An
  unknown or cancelled write outcome yields no receipt.

## Goals

Goal synthesis is read-only; the Gateway route owns persistence. The evaluator
uses PII redaction and the oneshot path, excludes evidence tool results, keeps
the newest turn within its 12,000-character budget (even for oversized pastes),
and caps summary compaction at half to preserve recent constraints.

## Server-installed capabilities

Capabilities are request-scoped and installed by the server (scheduler,
conversation reader, client hints). Caller-supplied copies are rejected in both
context carriers and never restored from checkpoints. Run metadata and hidden
messages are display data, not authority. Scheduled goals use a fresh thread
and are removed before terminal commit. Retry goal evaluation only for malformed
verdicts from normal model completion; other failures are final. A truncated
workspace snapshot cannot prove a file is absent.
