# Frontend source (`frontend/src/`)

`app/` holds routes, `components/workspace/` the chat UI, and `core/` the
framework-free logic. See [conversation UI ownership](../docs/conversation-ui-ownership.md)
and [frontend verification commands](../AGENTS.md#verify).

## Threads and streaming

- Key local turns by display ID so they survive the SDK assigning a `threadId`.
- Disable retries only for the initial `POST /runs/stream` to avoid duplicate
  runs. Keep the SDK retry budget for stream reads.
- Set `onRequest: withGatewaySession` on every LangGraph SDK client. Default
  `same-origin` credentials omit the cookie on direct cross-origin Gateway
  requests, causing 401s even when `fetcher.ts` works.
- On a replay gap, reload durable state and rejoin without finishing the turn
  or cancelling the run.
- Run lists can be stale. Never rejoin a run the mounted hook saw finish.
  Poll for completion when no stream follows a run and no `onFinish` will fire.
- Reject unsupported stream modes before sending. Never send a partial list
  or fall back to `values`.
- `patches/` makes the SDK's `messageMetadata` run once per loaded history. It
  otherwise compares all messages with each other on every render. Carry the
  patch over when you upgrade the SDK.
- Keep SDK `throttle: true`. Test trailing debounce on continuous streams before
  switching to a numeric delay.
- Schedule timers in effects with cleanup. Tool updates re-render often.
- The SDK treats throws from `onFinish` as stream errors. Contain page listener
  failures in `useThreadStream` and catch browser errors at the call site.
  Even a feature-detected `new Notification()` can throw.
- **Queue and Steer.** Release rejected attempts only on HTTP 409 without a
  recovered receipt. On uncertain failure keep the run, request ID and draft
  because the server may have accepted the input.

## Messages

- Match history, checkpoint and live copies by message ID. Provider tool-call
  IDs repeat across runs.
- Text and tool calls can share a message and arrive at different times. Keep
  text and reasoning in the same order in the processing group and settled bubble.
- Render duration and workspace-change badges once per run at the anchor chosen
  in `core/messages`, even across multiple assistant bubbles.
- Use structured status via `core/messages/tool-error.ts`. Inferring failure
  from result text misclassifies normal output.
- Read tool-call display text with `stringArg` from `core/tools/utils.ts`.
  Even a valid `description` can be an object and crash the page as a React child.
- **Exports read every persisted page.** The loaded window and the compacted
  checkpoint both omit messages.

## State and storage

- **Server state is authoritative.** `ThreadState.artifacts` is the artifact list.
  Session storage keeps panel UI state only, and an empty first stream value must
  not overwrite restored state before history loads.
- Recover `present_shared_artifact` paths from history only when all matching
  receipts confirm the same successful handoff.
- **A truncated preview is never an editing baseline.** Its ETag can equal the
  full file's. Editing and saving need the complete content.
- **Account preferences are scoped to the account.** A late response for a
  previous account is dropped, and legacy unscoped settings are never uploaded.
  Automatic model or mode resolution writes nothing to the account. Only an
  explicit user choice does.
- **Composer drafts are per tab.** New-chat pages use a stable scope because their
  runtime thread ID changes on every reload.
- **Credentials stay out of browser storage.** The session and CSRF cookies belong
  to the Gateway.

## Untrusted input

- Links in tool steps and Markdown come from the model or a provider. Pass them
  through the shared `isSafeHref` allowlist and render rejected ones with
  `UnsafeLink`.
- Knowledge sources come only from native tool artifacts. Message text and
  metadata cannot create a source. Excerpts render as plain text.
- Plugin mention IDs, imported Agent packages and uploaded names are input for the
  Gateway to validate. They grant nothing in the UI.
- Maps keyed by external strings use own properties, so `constructor` and
  `__proto__` fall back like any unknown key.

## Rendering

- Server Components by default. `app/layout.tsx` reads no cookies and imports no
  chat-only styles, so the public `/` stays static.
- Build chat paths with `core/threads/utils.ts::pathOfThread()`. It encodes agent
  names and thread IDs.
- Streaming Markdown plugins come from the shared `core/streamdown` config. Keep
  wrapper behaviour in workspace components and leave the generated AI elements
  unedited.
- The three right-hand panels share one `ResizablePanelGroup` in `chat-box.tsx`.
  A separate branch per panel loses the drag handle.
- Composer permission checks run in `InputBox.handleSubmit` after the command is
  classified and before the thread is prepared or the draft cleared.
