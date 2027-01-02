# Gateway thread lifecycle invariants

Read this guide before changing thread branching, regeneration, edit replay, or
archive/search metadata behavior. It supplements the Gateway module guide.

A successful `POST /api/threads` makes the thread state readable. If the
metadata row was saved but its first checkpoint write failed, retrying with
the same thread ID seeds the missing checkpoint from the stored metadata.
An existing head is preserved. If another writer owns the thread while a
seed is still needed, the endpoint returns 409 and the caller can retry.
SQLite and PostgreSQL stage the seed in a transaction and recheck the writer
lease and thread incarnation before commit. A stale creator rolls back and
returns 409. Checkpoint deletion and seed publication are serialized, so a
successful delete also removes any seed that committed first. Recreating the
same thread ID starts with the new thread's metadata.

**Branch/regenerate checkpoint invariant**: `app/gateway/checkpoint_lineage.py`
walks `parent_config` rather than globally ordered checkpoint history so replay
anchors stay on the selected lineage after regenerations create sibling branches.
New conversation branches persist the pre-user replay anchor before their visible
head through the state mutation graph, which preserves materialized state in both
full and delta checkpoint modes. Chronological compatibility lookup is available
only when the checkpoint head has no recorded parent link. An explicit lineage
that ends before a replay base or contains a cycle or invalid link fails closed.
Existing single-checkpoint branches are never repaired by copying a raw
checkpoint because delta state is not self-contained in one tuple.
Both lookups additionally require the replay base to be a **settled** checkpoint
(`has_pending_tasks` — no scheduled `next` tasks). A checkpoint with pending tasks
is a mid-run snapshot: resuming from it replays the writes of the node that was
about to run. Message ids alone cannot exclude those, because middleware may
rewrite a message's id inside the run that produced it — `DynamicContextMiddleware`
moves the first user turn to `{id}__user` and gives `{id}` to the injected
reminder, so every checkpoint written before it holds the same prompt under an
unmatched id. Selecting one of those re-added the original prompt *after* the
edited one, and the model answered the question the edit was replacing (#4531).
`next` is not derivable on the degraded raw-checkpoint read path, which reports no
tasks; absence of evidence stays permissive there rather than failing closed.
Edit replay resolves its base through the same lineage-first path as regenerate;
it must pass `head_checkpoint` or it silently degrades to the chronological scan
that cannot tell sibling branches apart. Branch, regenerate, and edit replay
share a deadline for the linked lookup of the replay base. Changing
`max_recursion_limit` for future runs does not affect that lookup. The Gateway
logs lookup deadline expiry and returns HTTP 504. A `TimeoutError` raised by
the checkpoint store before the deadline propagates to the generic HTTP 500
handler. The chronological compatibility lookup retains its fixed checkpoint
window.
An edit replay that pauses for tool approval stays the current attempt: the edit
remains in thread state and replaces the source turn in history. Only a failed,
timed-out or cancelled attempt restores the pre-edit checkpoint; once the pause is
answered, the resume run is an ordinary run and its failure keeps the edit.
Replay source lookup excludes failed edit attempts and superseded runs before
counting messages in the history window. The prepare response for an unchanged
Edit & Rerun carries the current title and the source message's files, quoted
messages, skill references, extension mentions, and knowledge scope.
Regenerate and Edit & Rerun preserve inline images and document attachments.
An unchanged edit retains interleaved captions, including their surrounding
whitespace. Replay and history restoration use saved user text to recognize
current and legacy upload preambles and distinguish captions from document
bodies. The model request frames captions and plaintext documents in place.
History retains their original text and attachment order.
When replay replaces the text of a mixed-content message, the replacement
occupies the first text position.
Conversation references are per send. Regenerate and
Edit & Rerun omit the source message's conversation chips, and the run can read
referenced conversations only when its request attaches them explicitly.
A changed prompt can receive a new title when its replay base is untitled.
A stopped turn is editable when its owner-scoped run journal shows a terminal
assistant text reply and no pending clarification, even if the reply has yet to
reach a checkpoint.
Regenerate applies only to the latest user input. If a newer prompt or confirmed
clarification follows the selected reply, the Gateway returns HTTP 409 even
when the newer run stopped before checkpointing an answer. The chat hides
the previous turn's Regenerate button when a new prompt or clarification
card appears.
For an interrupted run, the requested ID must match the latest visible
assistant text in that run's journal. A goal continuation can stream a newer
reply without changing the checkpoint. In that case, preparing the older
checkpointed reply returns HTTP 409. Preparation returns HTTP 404 for an
unverified ID missing from the checkpoint.
Regenerate and Edit & Rerun rewind the checkpoint past the source prompt while
hiding only one `regenerate_from_run_id` in the message journal, so both
prepare endpoints return HTTP 409 when a hidden control run (such as a
background worker wakeup) or another cross-run boundary sits between the source
prompt and the target reply; sending a new message restores normal replay on
subsequent turns. Same-run controls (such as in-run goal continuations),
`summary` messages, and confirmed hidden `human_input_response` replies remain
replayable. When a branch or checkpoint-seeded thread groups an inherited turn
(including an inherited background update) under one synthetic `branch_seed` or
`checkpoint_history_seed` run, immediate regeneration stays allowed until a new
cross-run update arrives on that thread. Checkpoint history backfills record
the source checkpoint ID so hidden controls after the last answer are covered
only while they match the inherited snapshot. If an older backfill has no
source ID, the exemption ends at the answer. The seed boundary follows the
same linked checkpoint walk as the replay base. Journal lookups page back to
the target answer and the latest confirmed input before it, including when
a rolled-back retry left more recent events.
Submitting a prepared replay rechecks the answer, owning Run and base checkpoint
under the thread lock. A report that arrives between preparation and submission
can invalidate either replay mode. The Gateway returns HTTP 409 before rewinding
and the client must prepare again against the updated conversation.
When the prompt changed, the edited message copies its uploaded files and
quoted-message context from the source message. Its @ selections,
`skill_references` and `extension_mentions`, are copied only while their
"@label" text is still in the replacement text: the composer sends each
selection as metadata and shows it as that text, so the edit box shows the
selection as text and deleting the text drops it. The "@" must
start a mention under the composer's picker rule, optionally inside Markdown
emphasis, strikethrough or code markers such as "**@label**", so "@label" inside
an email address or URL does not keep a selection, and "@label" followed by a letter,
mark, number, "_" or "-" is a longer word unless that text closes the opening
markers, as in "_@label_". As when the composer restores labels,
the longest label is matched first, so "@Alice Chen" does not also keep a
selection labeled "Alice". Selections that share a label, such as two members
shown as "Release / Alice", cannot be told apart in plain text. They are kept
only while the edited text still has every non-worker "@label" the source text
had, and are all dropped otherwise. Both counts exclude verified worker spans.
For older messages without positions, each inline worker accounts for one
full-title match without binding a task ID to a guessed position. A worker with
no spare match beyond the original same-label selections stays detached.
Other metadata is not copied.

A branch reserves the child thread and creates its ownership record before
writing its replay base and head. The gateway checks the child reservation
before each write, including each step of rollback. If a peer takes over,
the old request drains the write already in progress and returns HTTP 409
when it detects the loss. If a checkpoint write fails while the gateway still
holds the reservation, it removes the child checkpoints before removing the
ownership row. If cleanup stops early, the owner can delete the incomplete
branch through the regular thread deletion endpoint.

### Chat archive

`POST /api/threads/search` accepts an optional strict boolean `archived`: omitted
or null preserves the unfiltered API, true selects only JSON boolean
`metadata.deerflow_archived=true`, and false includes missing/null/non-true legacy
flags. Both SQL and Memory thread stores filter before limit/offset and retain
owner isolation. PATCH validates archive flags as booleans; pin/archive-only
boolean metadata writes use `touch=False` to preserve activity ordering. Archive
never changes runtime status, checkpoints, files, schedules, or read permissions.
