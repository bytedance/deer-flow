# Workspace UI

## Token usage dashboard

Open **Token usage** in the workspace sidebar (`/workspace/usage`) to review
your recorded tokens over the last 7 or 30 days, daily input/output totals,
cache-hit input tokens by model, and paginated run history with failure filters.
Run history covers all dates independently of the selected chart period.
Conversation links use each run's recorded assistant to open the default or
matching custom-agent chat.
Periods with no recorded runs show an empty message without a date axis or
zero-filled daily details; runs with zero reported tokens still show details.

Reporting requires `runs:read` permission and a SQLite or PostgreSQL database;
it is unavailable in the static demo. Counts reflect persisted provider usage,
may be incomplete during active runs or when providers omit usage, and are not
a provider bill. Cache hits count toward input tokens. Before adding calls to
each model's totals, DeerFlow caps each call's cache hits at its input count.
The reporting window and daily totals follow your browser's time zone,
including daylight saving changes. Each run counts toward the local date it
started. If the browser's time zone is missing or unrecognized, the dashboard
uses the current UTC offset for the entire period.
The page reuses the existing `/api/console` APIs; their optional cost and currency
fields and server-side pricing configuration remain supported.
See [dashboard behavior and design](../../frontend/docs/token-usage-dashboard.md).

With token tracking enabled, `llm_call_count` includes completed calls from
the lead agent and middleware such as title generation and summarization.
For these calls, an explicit zero counts as known usage. A later report
updates the token totals without counting the call again.

When a provider omits usage, token totals still include all reported tokens.
The Console API returns `null` for the affected run's cost and for cost
totals that include the missing report, including the model, day, selected
period and overall statistics.

For subagent batches, a missing usage report also makes these costs unknown.
A retry with reported usage cannot fill in the earlier attempt's cost.
Only windows that include the missing report are affected. Batch item counts
and token summaries still reflect measured usage only. A batch model with
only missing usage reports does not add a row to the per-model breakdown.
Previously discarded reports cannot be recovered.

## Workspace

The workspace keeps a collapsed icon sidebar visible on narrow screens. Its
toggle opens the full navigation drawer; closing the drawer returns to the icon
bar without changing your saved desktop sidebar preference. Navigating to another
page also closes the mobile drawer and preserves the destination page's focus.
Dismissing the drawer returns keyboard focus to the control that opened it.
The Agents gallery header wraps to the available width so its import and create
actions remain visible beside the compact sidebar on narrow screens.

Screen readers announce the main chat button as **Send** when composing a
message and **Stop current task** while a response is streaming, in the
workspace language. Use the separate **Send update** button to queue or steer
a running task when those controls are available.
A steer pending at the final check before tool dispatch sends the agent back
to the model with the new input so it can reconsider the planned actions.

If **Stop current task** cannot reach the server, the reply stays open and a
message says that the task may still be running. Press it again.

If your connection drops partway through a reply, keep the tab open. The chat
tries to pick up where it left off without sending your question again.

When a chat recovers a gap in its live stream, it keeps the submitted question
visible while it reloads the saved conversation and resumes the same run.

If a chat cannot reconnect to a running task's live output, it keeps checking
the task's status. When the task ends, the chat stops showing it as running and
loads its final messages without a page reload.

After a successful reply in a regular or custom-agent chat, you may see a
suggested next message in gray in the empty composer. Press **Tab** or click
**Accept** to copy it into your draft. You can edit the text before pressing
**Enter** to send. Press **Esc** or start typing to dismiss it for this turn.

[Suggestions](../../backend/docs/CONFIGURATION.md#follow-up-suggestions)
can appear even if the settings finish loading after the reply. Stopped or
failed replies do not trigger suggestions. Switching chats or models, attaching
a file, or adding a quote dismisses the suggestion, even if it is still loading.
Searching the model picker keeps the suggestion available.

With the composer empty, press **Up** to recall earlier prompts from the
loaded chat history and **Down** to move forward. Recall includes text from
OpenAI `input_text` blocks but leaves out attachments.

Fill in selected template fields before sending or using **Send update**.
You can send bracketed text you type yourself, including
a replacement of an entire field with the same spelling. An edit that covers
only part of the field and preserves its text keeps the field unfinished.
A partially changed field becomes unfinished again if consecutive edits in
the same spot restore its original text. For example, delete the closing bracket
and the following comma, then retype the bracket in place. Dragging the field
to another position within the same draft keeps it unfinished.

Drafts keep unfinished fields across reloads and reference edits. Undo and
redo restore the corresponding send check, including after pasting into a draft
with references. A draft restored by undo survives an older send of identical
text. Polishing preserves the field or keeps the original draft if the rewrite
cannot identify it. Choosing a new template cancels the current polish request.

### Run status in the sidebar

Set the top-level `sidebar_run_status` key to `true` in `config.yaml` and
refresh the workspace to show these markers. It is off by default. Turning it
off preserves the original unread indicators and does not affect scheduling.

Recent chats and chats grouped under projects have one status slot on the right.
Hover over a marker for its label; screen readers can read the label too.

| Marker | Meaning |
| --- | --- |
| Thin rotating ring | A chat run is queued or a run is in progress. Hover to distinguish the two; with reduced motion enabled the ring stays still. |
| Small gray clock | A scheduled task is waiting to run. |
| Amber question bubble | Waiting for your answer or approval. Open the chat to respond. |
| Solid blue dot | Completed. |
| Solid red dot | Failed or timed out. |
| Solid amber dot | The scheduled goal was not met or could not be checked. Hover to distinguish them. |

Chat-created schedules appear on their chat's row. Schedules without a chat
stay on the Scheduled Tasks page. A chat's origin clock stays visible regardless
of its run status. Once the open chat displays a result, its result dot clears in
this browser even with the sidebar closed. The original unread dot is controlled
separately by the server. Once a result is viewed, a recurring task with a next
run in the same chat returns to the waiting clock on the right unless the
original unread dot is shown. A manual pause has no run marker. An automatic
pause after three missed goals preserves the last amber outcome. A browser shows
new results from when it first uses the feature, including runs it saw in progress,
without reviving historical results. Runs stopped
from the composer have no status marker.

Only structured requests show the reply marker. Older runs recorded as
successful before this feature are not backfilled.

### Background workers

The background worker panel shows progress and artifacts and lets you review
tool approvals. In the panel or the full worker conversation, answer the
current clarification card or use
**Reply to worker** when the worker pauses for a text answer. Each question
has its own reply draft. Your unfinished follow-up returns after the pause.
Use **Continue this worker** in the panel to write a follow-up. Sending a
follow-up to a completed or failed worker reopens it. In the full worker
conversation, use **Queue** to send a text update while it is running.

If a background worker’s authorization expires, select **Renew authorization**
in its panel or full conversation to resume sending messages and replying to
requests.

## Customize the sidebar menu

Open the **More** entry in the sidebar and choose **Customize menu**. Drag the
handle beside an entry to reorder it within its group, or drag it between the
menu and **More**. While a dragged entry is over the other group, a line marks
where it will land. Releasing the pointer outside both groups cancels the drag.
The arrow button on each row moves an entry between the two
groups without dragging, and the dialog saves every change immediately.

**New chat** sits above the main menu and cannot be moved; **Search** and
**Chats** are ordinary entries in the shipped order, Search first. Entries the
current user cannot see, such as
**Token usage** without `runs:read`, are not offered in the dialog. An entry
whose feature is switched off, such as **Agents** when the agents API is
disabled, stays visible and can be rearranged, but remains inert and is greyed
out with a "feature not enabled" reason in the menu, in **More**, and in the
customization dialog. A server state that still leaves the page usable does not
grey the entry: while the scheduler is paused, **Scheduled tasks** stays a
normal link and the page explains that automatic runs are off. Moving an entry
into **More** changes only the sidebar, not the page's route or its permissions.
**Search** can be collapsed into **More**, and **⌘K / Ctrl+K** continues to
open search.

For a signed-in account the layout is saved on the account and follows it
across browsers and devices; an account without a saved layout shows the
shipped order until it is customized. Clearing browser storage does not lose
that layout: the cookie mirror keeps the saved order on the next first paint,
and the workspace reads it back from the account. If the browser cache and the
cookie are both gone, the layout stored in this browser (usually the shipped
order) appears until that read completes.
Simultaneous edits on two devices keep the last save. Right after an account
switch the first server-rendered paint can briefly show the previous order
until the account's layout loads. In the static demo, with authentication
disabled, or against an older Gateway without account layout support, the
layout is saved in this browser instead; cleared storage or an unreadable saved
layout then falls back to the shipped order. A layout edit that has not reached
the account, including one made before the account read completes or carried
over from an earlier session or closed tab, stays saved in this browser when
the Gateway or account layout cannot store it. A layout this client cannot read,
such as one saved by a newer version, stays read-only against routine saves; an
explicit layout edit or a readable layout replaces it. A malformed value stored
in the account is reported by the Gateway as no layout. Entries added in a newer
version are inserted at the position
their default order implies even when an older saved layout does not mention
them. A saved entry whose visible neighbors are all hidden stays at the end of
its group.

## Search conversations and messages

Use **Search** in the sidebar or **⌘K / Ctrl+K** to find conversation titles and
visible user/assistant message text, including code. Filter by conversations or
messages and include archived chats. Results show matching excerpts; selecting a
message opens its historical context, with earlier/later navigation and a **Return
to latest messages** button. Type `>` for new chat, settings and keyboard commands.
Title search is built in. Enable message search with the packaged
[workspace search extension](https://github.com/deer-flow/deerflow-extension-workspace-search#readme).
Install from the DeerFlow checkout root, then follow the extension's configuration
instructions and restart Gateway.

```bash
make extension-install SOURCE="deerflow-extension-workspace-search==0.1.0"
```

Its first search backfills existing history and shows progress while indexing.

### PostgreSQL upgrade

When upgrading from a version that predates serialized index refreshes, stop
every Gateway process sharing the workspace search index and wait for them all
to exit. Then start the upgraded processes. Use the same sequence when rolling
back across this change. Mixed versions can deadlock refreshes and repeatedly
rebuild the same index.

After upgrading the workspace search extension, each user's first message search
rebuilds any PostgreSQL thread indexes created before concurrent refreshes were
serialized. This clears duplicate hits even for conversations that have not changed.

## Chat Archive

Deleting a chat from the sidebar requires confirmation showing its title. Deletion removes the conversation and its files and cannot be undone.

Use **Archive chat** in a recent chat's sidebar menu to hide completed work while keeping its messages, files, and original link. The success message offers **Undo**. Open **Chats → Archived** to find archived conversations and restore them individually; an open archived conversation also shows a restore button in its header. Search filters the titles of loaded conversations, with **Load more** for older entries.

Archive and restore preserve the chat's activity time and pinned state. Archiving does not stop a running task or pause its schedules, and new activity does not automatically restore it. Use the existing Delete action when you intend to remove a conversation and its files.
