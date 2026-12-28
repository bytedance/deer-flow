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

## Local Bots preview

The **Bots** sidebar entry opens `/workspace/bots` alongside **Chats**. Each Bot has a separate conversation, memory and files in an external Bot Host. Creating a Bot does not create a regular Thread or change an existing one. This preview is off by default; it requires the companion Bot Host with workspace support, not just the DeerFlow Gateway.

Use this local mode only in a trusted, single-user development environment with synthetic data. The desk has no account authentication here. Do not enable it for a shared service or expose it through a tunnel; for signed-in accounts use [Bots for signed-in accounts](#bots-for-signed-in-accounts). It accepts one configured workspace origin; every page at that origin can access the local Bot catalog. The browser talks directly to the desk without sending Gateway credentials.

1. In an already configured [Bot Host checkout](https://github.com/YukoOshima/deerflow-bot-host/pull/9), start `.venv/bin/python host.py --backend process serve`. In another terminal in the same directory, run `.venv/bin/python desk.py --port 8787 --workspace-origin http://localhost:2026`. Both commands must use the same state directory.
2. For a local DeerFlow development stack already running in single-user mode (`DEER_FLOW_AUTH_DISABLED=1`), set `NEXT_PUBLIC_BOT_DESK_PORT=8787` before starting the frontend. Restart it after changing the port. In this mode the entry is unavailable on static sites, in authenticated workspaces and on non-loopback hosts.
3. Open `http://localhost:2026/workspace/bots`. Match the origin exactly: localhost and 127.0.0.1 are different. Choose **Create Bot**, enter a name and optional instructions, then send the first message to wake the Bot. Use **All Bots** to switch and **Chats** to return to regular Threads.

### Bots for signed-in accounts

With authentication enabled, Bot Host can run in owner mode. Each Bot then belongs to one DeerFlow account, and nobody else can see or use it, including administrators. The operator starts both Bot Host processes with `--owner-gateway`, enrolls each account with a personal access token, and sets `DEER_FLOW_INTERNAL_BOT_DESK_URL` (for example `http://127.0.0.1:8787`) for the frontend at build time and at run time. The complete steps, the limits and the IM adapter interface are in `OWNER.md` of the Bot Host checkout.

The workspace reaches the desk through `/bot-desk/` on its own origin, and the desk verifies the session with the Gateway on every request. Bot Host also verifies the owner before a Bot wakes and every 30 seconds while it is awake. If the account is disabled, the token is revoked or the Gateway cannot answer, live replies stop and the Bot is paused. Messages stay queued and run after the operator renews the authorization. An interrupted turn starts again, so its tools can run twice. The DeerFlow catalog below is not available in this mode.

If your session ends or the account in this browser changes, the workspace hides your Bots, their settings and their conversations at the next request the desk refuses, and it discards unsent drafts. They stay hidden while Bot Host is unreachable, and return only after the desk verifies the same account again. An account that is not enrolled can open the page, but a refused **Create Bot** request also hides the page and discards the draft, because the desk gives the same answer when the account has changed. The message asks you to sign in again or have the operator enroll the account. Choose **Retry** to check access again. If the workspace opened while the Gateway was offline, **Bots** appears once the Gateway confirms your account.

Choose a preset avatar or upload a JPEG, PNG or WebP up to 5 MB. The browser crops a square 96 px JPEG before saving. **Host default** uses the operator's model when configured, otherwise the offline demo. The demo echoes text and accepts commands like `remember cedar` and `recall`. Only a real model interprets instructions and the built-in summarization, translation and planning prompts. Keep secrets out of instructions.

### Live Bot replies

Sending a message queues it once. After the Bot starts its Run, the workspace joins that Run to show live assistant text. Switching back to Chats, opening another Bot or closing the tab disconnects the viewer without cancelling the work. Open the Bot again to see the latest history. A short reply may finish before the stream opens.

If streaming is interrupted, the workspace keeps the last preview visible and tries to rejoin the same Run up to three times. Replayed text replaces the preview only after the same message ID and the full visible prefix match. If the beginning of a long reply is no longer available, the workspace shows new text below a partial-reply notice and keeps earlier fragments separate. If another reconnect skips more text, those fragments remain visible until the saved reply arrives. After 15 seconds of stable streaming, the next interruption gets a fresh set of retries. The workspace keeps checking for a saved reply and never resends the message. The saved reply replaces the preview when complete. Scroll up to pause automatic scrolling and return to the bottom to resume it.

### Bot Items

Open **Items** above a Bot conversation to see the durable work records of that Bot. Opening the section sends nothing. Choose **Wake Bot and load Items** to read them: Bot Host keeps no copy, so every listing or change wakes a sleeping Bot and can wait behind a running turn. The workspace never loads Items on a timer, on focus, after a reconnect or when you return to the page.

The list shows the Items that need you with their question, the other open Items and the ones that closed last. You can create an Item and move it to another state. Moving it to **Needs you** requires a question. Closing an Item as done or canceled asks for a confirmation, because it cannot be opened again. Bot Host accepts at most 100 open Items and three that need you. Answer a question in the chat and then move the Item: a chat reply does not move it, and an Item does not send a message.

Each move names the revision on screen. If the Item changed elsewhere, the Bot refuses the move, and the workspace reloads the list and leaves the decision to you. If a result is not confirmed, the change may already be saved. **Retry this change** repeats exactly the same request, which the Bot applies at most once. Nothing is repeated without that click. **Stop retrying** gives up the request. Then reload the Items to see whether it was saved before you make the change again.

The Items, drafts and unconfirmed changes on screen are discarded when you sign out, switch the account or the Bot, open the settings, or when the settings, registration or owner authorization of the Bot change. The page does not send a discarded change again, but a request that already reached Bot Host can still finish there. Load the Items again to check. Items need a Bot Host and desk with the Item API, and a rebuilt image for cloud units.

### Connect the DeerFlow catalog

Start the matching Bot Host with `BOT_DEERFLOW_ROOT=/absolute/path/to/deer-flow` before the host command in step 1. Use the same trusted checkout, local data directory and operator environment as the single-user Gateway, with authorization disabled. The process and local container backends support this integration; Kubernetes does not. Without this setting, built-in choices still work.

- **Models** lists configured and enabled managed profiles by name. Selecting one pins that profile, rather than changing the classic chat default. The host runs the native model client; provider credentials are not copied into the Bot. Models without incremental output return a completed reply.
- **Skills** searches installed and enabled skills. Install or enable skills in Capability Center before selecting them. Only selected Markdown instructions are loaded (60 KiB total), not scripts, attachments or secret-dependent skills. A real model is needed to interpret them.
- **MCP** lists tools from servers explicitly approved by the operator, for example `BOT_MCP_SERVERS=docs,search`. Configure these servers in the shared DeerFlow configuration, then restart Bot Host. Only trusted HTTP/SSE servers with read-only tools are supported. A read-only hint is a server declaration, not proof of safety. Do not approve an untrusted server. Local commands, OAuth and write tools are not enabled through this picker.

Refresh settings after catalog changes. If a catalog fails to load, the editor keeps its unverified selections and excludes them from bulk removal. Retry to verify them, or explicitly remove an unverified selection before saving. If an MCP server fails discovery or its configuration changes (including header rotation), restart Bot Host with the updated configuration to refresh its tools. Replace or remove confirmed missing selections before saving. Changes take effect on the next boot. Personality revisions remain in local control storage until the Bot is deleted.

In an existing chat, select a visible passage and choose **Hand off to Bot**. A selection inside one plain text fragment can prefill the draft. For longer selections, links or mixed formatting, paste the excerpt manually. Review the destination and text before sending. This adds one message to the selected Bot's conversation. It does not move the Thread or automatically copy history, files or future messages.

Review file, memory, external write and shell permissions separately. Skills never grant tools. External writes still require a host grant. Shell access can read and modify sandbox files independently of file tools. New Bots leave shell and external writes off. Older Bots keep their original access until edited.

If a turn blocks the queue, wait for the host to confirm that the Bot has stopped. You can then change an unavailable model or remove a missing skill in **Bot settings**. Review any tool side effects before confirming a retry: the same message starts a new attempt and tools may run twice. Later messages keep their order. If retry is unavailable, ask the host operator to verify shutdown and storage ownership.

Open **Bot settings** in a conversation. Save after the Bot finishes its queue and sleeps; changes apply on its next wake. The desk shows the last 50 turns. **Delete Bot** requires confirmation, stops the Bot and starts permanent cleanup. A deleting Bot cannot chat or be edited. If cleanup is blocked, check the host and retry deletion from the Bot list. If any request is not confirmed, check **All Bots** before submitting again.

Each settings page edits the version it opened, including the model, skills, tool permissions and avatar. If another tab or the host operator saves first, or the Bot is deleted and registered again under the same name, your draft cannot be saved, even if the settings have since returned to the same values. This keeps an old page from restoring a tool permission that someone revoked. The draft stays on screen so that you can copy text from it. Choose **Discard draft and load current settings** to continue. The notice can also appear after a save whose confirmation was lost; loading the current settings shows whether it took effect. Update Bot Host, its desk and the workspace together: the workspace does not save settings through a desk that reports no version, and Bot Host refuses a desk update without one. Commands of the host operator do not need a version.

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

The layout is saved in this browser, not on the account: accounts signed in to
the same browser share it, and another browser or device keeps its own menu.
Cleared storage or an unreadable layout falls back to the shipped order, and
entries added in a newer version are inserted at the position their default
order implies even when an older saved layout does not mention them. A saved
entry whose visible neighbors are all hidden stays at the end of its group.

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
