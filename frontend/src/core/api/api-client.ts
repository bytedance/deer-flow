"use client";

import type { Message } from "@langchain/langgraph-sdk";
import {
  Client as LangGraphClient,
  RunsClient,
} from "@langchain/langgraph-sdk/client";

import { getLangGraphBaseURL } from "../config";
import { isHiddenFromUIMessage } from "../messages/utils";
import { isStaticWebsiteOnly } from "../static-mode";
import {
  messageIdentity,
  trustedMessageSeq,
  withRecoveredInputSeq,
} from "../threads/message-order";
import {
  loadStaticDemoThread,
  loadStaticDemoThreads,
  staticDemoThreadState,
} from "../threads/static-demo";
import type { AgentThreadState } from "../threads/types";

import { isStateChangingMethod, readCsrfCookie } from "./fetcher";
import { forceChatRunStreamOptions } from "./stream-mode";

/**
 * SDK ``onRequest`` hook that sends the Gateway session with every LangGraph
 * request, the way ``fetcher.ts:fetch`` does for the REST endpoints.
 *
 * - ``credentials: "include"``: the SDK leaves fetch at the browser default
 *   (``same-origin``). A directly configured Gateway URL such as
 *   ``http://localhost:8001/api`` is a different origin from the frontend, so
 *   without this the session cookie stays behind and every chat request 401s.
 * - ``X-CSRF-Token``: minted from the live ``csrf_token`` cookie for
 *   state-changing methods. Reading the cookie per request (rather than
 *   baking it into the SDK's ``defaultHeaders`` at construction) handles
 *   login / logout / password change cookie rotation transparently. The SDK
 *   path and ``fetcher.ts`` share :func:`readCsrfCookie` and
 *   :const:`STATE_CHANGING_METHODS` so the contract stays in lockstep.
 */
function withGatewaySession(_url: URL, init: RequestInit): RequestInit {
  const prepared: RequestInit = { ...init, credentials: "include" };
  if (!isStateChangingMethod(init.method ?? "GET")) {
    return prepared;
  }
  const token = readCsrfCookie();
  if (!token) return prepared;
  const headers = new Headers(init.headers);
  if (!headers.has("X-CSRF-Token")) {
    headers.set("X-CSRF-Token", token);
  }
  return { ...prepared, headers };
}

// Run statuses that have reached a terminal state where no further streaming
// is possible. Reconnecting (``joinStream``) to such a run either 409s or, once
// the backend's in-memory stream bridge is reaped (``worker.py`` calls
// ``publish_end`` unconditionally, including for interrupted runs, then reaps
// the bridge after 60s), blocks forever on a drained condition variable —
// pinning ``isLoading`` true so the submit button stays a stop button and the
// first message after a reload never sends. The ``joinStream`` wrapper below
// short-circuits these *before* joining.
//
// ``interrupted`` is included because in DeerFlow it is only ever written by
// ``RunManager.cancel()`` (a user-initiated stop); the resumable human-in-the-
// loop path uses ``Command(goto=END)`` (``ClarificationMiddleware``), which
// ends the run as ``success``, not ``interrupted``. So an interrupted run has
// nothing left to stream — its state lives in the checkpoint, fetched
// independently by ``useThreadHistory``, and resuming means a fresh ``submit``.
//
// ``error``/``timeout`` are terminal too, so a reload within the ~60s
// bridge-reap window no longer replays the buffered error event through
// ``onError`` — the transient error toast (``getStreamErrorToastMessage``) is
// dropped. The persisted error state still loads from the checkpoint via
// ``useThreadHistory``, so only the toast is lost; that is intentional, since
// surfacing a stale error toast on every reload is noise rather than signal.
const TERMINAL_RUN_STATUSES = new Set([
  "success",
  "error",
  "timeout",
  "interrupted",
  "waiting_for_input",
]);

// This is a rejoin budget: the original stream is not counted, so exhausting
// five recovery attempts can consume six streams in total.
const MAX_STREAM_GAP_RECOVERIES = 5;

// While recovering a reply, or reading the history after it, a request without
// an answer is given up after this time. It is long enough for a slow Gateway.
export const RESPONSE_TIMEOUT_MS = 120_000;

// Stop gives up sooner: someone is waiting to press it again.
const CANCEL_TIMEOUT_MS = 10_000;

export type StreamReplayGapData = {
  code: "stream_replay_gap";
  run_id: string;
  requested_event_id: string | null;
  earliest_available_event_id: string | null;
  latest_available_event_id: string | null;
  recovery: "reload_durable_state";
};

type StreamPart = {
  id?: string;
  event: string;
  data: unknown;
};

type ReconnectInputSnapshot = Record<string, unknown> & {
  messages: unknown[];
};

function streamOptionSignal(options: unknown): AbortSignal | undefined {
  if (typeof AbortSignal === "undefined") {
    return undefined;
  }
  if (options instanceof AbortSignal) {
    return options;
  }
  if (typeof options !== "object" || options === null) {
    return undefined;
  }
  const signal = Reflect.get(options, "signal");
  return signal instanceof AbortSignal ? signal : undefined;
}

function visibleHumanIdentity(
  message: Message | undefined,
): string | undefined {
  return message?.type === "human" && !isHiddenFromUIMessage(message)
    ? messageIdentity(message)
    : undefined;
}

function mergeReconnectInput(durable: Message[], input: Message[]): Message[] {
  const messages = [...durable];
  const positions = new Map<string, number>();
  const visibleHumanIds = new Set<string>();
  for (const [index, message] of messages.entries()) {
    if (typeof message?.id === "string" && message.id) {
      positions.set(message.id, index);
    }
    const identity = visibleHumanIdentity(message);
    if (identity) visibleHumanIds.add(identity);
  }

  for (const message of input) {
    const id = typeof message?.id === "string" ? message.id : undefined;
    const identity = visibleHumanIdentity(message);
    if (identity && visibleHumanIds.has(identity)) continue;

    const index = id ? positions.get(id) : undefined;
    if (index === undefined) {
      if (id) positions.set(id, messages.length);
      messages.push(message);
    } else if (identity && isHiddenFromUIMessage(messages[index]!)) {
      // Dynamic context can leave the input's ID on a hidden message while
      // its visible echo is still missing. Restore the input at that position.
      const seq = trustedMessageSeq(messages[index]!);
      messages[index] =
        seq === undefined ? message : withRecoveredInputSeq(message, seq);
    } else {
      continue;
    }
    if (identity) visibleHumanIds.add(identity);
  }
  return messages;
}

// A request that is never answered would keep the chat busy forever.
function limitWait(signal?: AbortSignal | null) {
  const limit = new AbortController();
  const timer = setTimeout(
    () => limit.abort(new Error("TimeoutError: The Gateway did not answer.")),
    RESPONSE_TIMEOUT_MS,
  );
  const abort = () => limit.abort(signal?.reason);
  if (signal?.aborted) abort();
  signal?.addEventListener("abort", abort, { signal: limit.signal });
  return { limit, stop: () => clearTimeout(timer) };
}

async function readWithinLimit<T>(
  signal: AbortSignal | undefined,
  read: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  const { limit, stop } = limitWait(signal);
  try {
    return await read(limit.signal);
  } catch (error) {
    throw limit.signal.aborted && !signal?.aborted
      ? limit.signal.reason
      : error;
  } finally {
    stop();
    limit.abort();
  }
}

/**
 * Recover the submitted input before replaying an active run. The incremental
 * chat stream intentionally omits `values`, so a page reload can otherwise
 * receive the run's AI/tool chunks before its human message has reached the
 * durable history feed. Initial streams supply the sanitized `submittedInput`
 * directly, avoiding a run-metadata read. Otherwise, use `kwargs.input` from
 * the supplied run record, falling back to `runs.get` when needed. Merge the
 * input into the latest durable values for one synthetic snapshot. Any read
 * failure is deliberately ignored so reconnect semantics remain unchanged for
 * deployments without run metadata.
 */
async function loadReconnectInputSnapshot(
  client: LangGraphClient,
  threadId: string,
  runId: string,
  run?: Awaited<ReturnType<LangGraphClient["runs"]["get"]>>,
  durableValues?: unknown,
  signal?: AbortSignal,
  submittedInput?: unknown,
): Promise<ReconnectInputSnapshot | undefined> {
  try {
    let input = submittedInput;
    if (input === undefined) {
      const resolvedRun =
        run ?? (await client.runs.get(threadId, runId, { signal }));
      const runKwargs = Reflect.get(resolvedRun, "kwargs");
      input =
        typeof runKwargs === "object" && runKwargs !== null
          ? Reflect.get(runKwargs, "input")
          : undefined;
    }
    const inputMessages =
      typeof input === "object" && input !== null
        ? Reflect.get(input, "messages")
        : undefined;
    if (!Array.isArray(inputMessages) || inputMessages.length === 0) {
      return undefined;
    }

    const resolvedDurableValues =
      durableValues ??
      (
        await readWithinLimit(signal, (signal) =>
          client.threads.getState(threadId, undefined, { signal }),
        )
      ).values;
    const normalizedDurableValues =
      typeof resolvedDurableValues === "object" &&
      resolvedDurableValues !== null
        ? resolvedDurableValues
        : {};
    const durableMessages = Array.isArray(
      Reflect.get(normalizedDurableValues, "messages"),
    )
      ? (Reflect.get(normalizedDurableValues, "messages") as Message[])
      : [];
    return {
      ...normalizedDurableValues,
      messages: mergeReconnectInput(durableMessages, inputMessages),
    };
  } catch (error) {
    if (error instanceof Error && error.name === "AbortError") {
      throw error;
    }
    return undefined;
  }
}

// The saved reply is all there is to show. Joining the run again would add the
// part that is already on screen twice.
export class StreamDisconnectedError extends Error {
  readonly status: unknown;

  constructor(cause: unknown) {
    super(cause instanceof Error ? cause.message : String(cause));
    this.status = Reflect.get(Object(cause), "status");
  }
}

export class StreamReplayGapError extends Error {
  constructor(
    readonly gap: StreamReplayGapData,
    readonly recoveryAttempts: number,
    readonly recoveryCause?: unknown,
  ) {
    super(
      `Unable to recover SSE history after ${recoveryAttempts} attempts (requested ${gap.requested_event_id ?? "initial stream"}, earliest ${gap.earliest_available_event_id ?? "none"})`,
    );
    this.name = "StreamReplayGapError";
  }
}

function parseStreamReplayGap(data: unknown): StreamReplayGapData {
  if (typeof data !== "object" || data === null) {
    throw new Error("Invalid stream replay gap payload.");
  }

  const value = data as Record<string, unknown>;
  const requestedEventId = value.requested_event_id;
  const earliestAvailableEventId = value.earliest_available_event_id;
  const latestAvailableEventId = value.latest_available_event_id;
  if (
    value.code !== "stream_replay_gap" ||
    typeof value.run_id !== "string" ||
    (requestedEventId !== null && typeof requestedEventId !== "string") ||
    (earliestAvailableEventId !== null &&
      typeof earliestAvailableEventId !== "string") ||
    (latestAvailableEventId !== null &&
      typeof latestAvailableEventId !== "string") ||
    value.recovery !== "reload_durable_state"
  ) {
    throw new Error("Invalid stream replay gap payload.");
  }

  return value as StreamReplayGapData;
}

/**
 * Shared matcher for the gateway's 409 conflict responses. The SDK surfaces
 * non-2xx responses as ``HTTPError { status, message }`` where ``message`` is
 * ``"HTTP 409: {\"detail\":\"...\"}"``, so a 409 may be detected either via the
 * numeric ``status`` or a substring of ``message``.
 *
 * Every passed ``needles`` substring must be present; this AND semantics is what
 * lets a caller distinguish sibling conflict branches by phrase (e.g. the
 * terminal-state cancel branch from the still-active-on-another-worker branch).
 *
 * Match strings until the API exposes a structured error code; the source of
 * truth is ``_cancel_conflict_detail`` / the store-only response in
 * ``backend/app/gateway/routers/thread_runs.py``.
 */
function isRunConflictError(error: unknown, ...needles: string[]): boolean {
  const status =
    typeof error === "object" && error !== null
      ? Reflect.get(error, "status")
      : undefined;
  const message =
    typeof error === "string"
      ? error
      : error instanceof Error
        ? error.message
        : typeof error === "object" && error !== null
          ? String(Reflect.get(error, "message") ?? "")
          : "";

  return (
    (status === 409 || message.includes("HTTP 409")) &&
    needles.every((needle) => message.includes(needle))
  );
}

// Store-only run cannot be streamed (no in-memory stream bridge on this
// worker): reconnect has nothing to rejoin.
export function isInactiveRunStreamError(error: unknown): boolean {
  return isRunConflictError(
    error,
    "not active on this worker",
    "cannot be streamed",
  );
}

/**
 * Matches the gateway's terminal-state cancel conflict, raised by
 * ``_cancel_conflict_detail`` in ``backend/app/gateway/routers/thread_runs.py``
 * as ``Run X is not cancellable (status: success|error|timeout)`` when
 * ``RunManager.cancel`` refuses a run that already finished.
 *
 * The sibling ``"not active on this worker and cannot be cancelled"`` branch
 * (run still pending/running on another worker in a multi-instance deploy) is
 * intentionally NOT matched — that is a real cancel failure on a live run and
 * must stay visible. Only the terminal-state branch is a true no-op.
 */
export function isRunNotCancellableError(error: unknown): boolean {
  return isRunConflictError(error, "is not cancellable");
}

/**
 * Preflight a reconnect and return the run record when it can be read. A
 * missing record or failed request returns ``undefined`` so a legitimately
 * active reconnect falls back to the original join and the terminal-state
 * check remains owned by the caller.
 *
 * Any error (404 for an evicted record, network blip, auth hiccup, …) falls
 * back to the original join so a legitimately active reconnect is never
 * silently suppressed.
 */
async function getReconnectRun(
  client: LangGraphClient,
  threadId: string,
  runId: string,
  signal?: AbortSignal,
): Promise<Awaited<ReturnType<LangGraphClient["runs"]["get"]>> | undefined> {
  try {
    return await readWithinLimit(signal, (signal) =>
      client.runs.get(threadId, runId, { signal }),
    );
  } catch {
    return undefined;
  }
}

export function clearReconnectRun(
  threadId: string | null | undefined,
  runId: string,
): void {
  if (typeof window === "undefined" || !threadId) return;

  const key = `lg:stream:${threadId}`;
  try {
    const storage = window.sessionStorage;
    if (storage.getItem(key) === runId) {
      storage.removeItem(key);
    }
  } catch {
    // Ignore storage access failures so reconnect cleanup never throws.
  }
}

function rememberReconnectRun(
  threadId: string | null | undefined,
  runId: string,
): void {
  if (typeof window === "undefined" || !threadId) return;

  try {
    const storage = window.sessionStorage;
    const key = `lg:stream:${threadId}`;
    const rememberedRunId = storage.getItem(key);
    // Another run may claim the pointer while durable state is loading.
    if (rememberedRunId !== null && rememberedRunId !== runId) return;
    storage.setItem(key, runId);
  } catch {
    // Ignore storage access failures so gap recovery remains usable.
  }
}

async function waitForStreamRetry(attempt: number, signal?: AbortSignal) {
  await new Promise<void>((resolve) => {
    const timer = setTimeout(finish, Math.min(500 * 2 ** attempt, 5_000));
    function finish() {
      clearTimeout(timer);
      window.removeEventListener("online", finish);
      signal?.removeEventListener("abort", finish);
      resolve();
    }
    window.addEventListener("online", finish);
    signal?.addEventListener("abort", finish);
  });
  signal?.throwIfAborted();
}

// A lost connection has no status, and a proxy answers with a 5xx while the
// Gateway is down. A 408 or 429 asks to try again.
function isDisconnectError(error: unknown): boolean {
  const status = Number(Reflect.get(Object(error), "status") ?? 500);
  return status >= 500 || status === 408 || status === 429;
}

async function loadSavedState(
  client: LangGraphClient,
  threadId: string,
  signal?: AbortSignal,
) {
  try {
    return await readWithinLimit(signal, (signal) =>
      client.threads.getState(threadId, undefined, { signal }),
    );
  } catch (error) {
    if (signal?.aborted || !isDisconnectError(error)) throw error;
    // Maybe only this read fails. The history starts with the same state.
    const history = await readWithinLimit(signal, (signal) =>
      client.threads.getHistory(threadId, { limit: 1, signal }),
    );
    if (!history[0]) throw error;
    return history[0];
  }
}

// A run that was lost can leave a save that ends with the question. Showing it
// would take the partial reply off the screen.
function hasReply(values: unknown): boolean {
  const { messages } = values as { messages?: Message[] };
  const last = messages?.filter((item) => !isHiddenFromUIMessage(item)).at(-1);
  return last?.type !== "human";
}

// Returns undefined while the run is still going, or nothing can say it ended.
async function loadSavedReply(
  client: LangGraphClient,
  threadId: string,
  runId: string,
  signal?: AbortSignal,
  submittedInput?: unknown,
) {
  try {
    const run = await readWithinLimit(signal, (signal) =>
      client.runs.get(threadId, runId, { signal }),
    ).catch(async (error: unknown) => {
      const status = Reflect.get(Object(error), "status");
      // The Gateway no longer has this run.
      if (status === 404) return null;
      if (status === 401 || status === 403) throw error;
      // Maybe only this read fails. The runs list has the status too.
      const runs = await readWithinLimit(signal, (signal) =>
        client.runs.list(threadId, { signal }),
      );
      return runs.find((item) => item.run_id === runId);
    });
    if (run === undefined || (run && !TERMINAL_RUN_STATUSES.has(run.status))) {
      return undefined;
    }
    const { values } = await loadSavedState(client, threadId, signal);
    if (!values) return undefined;
    const snapshot =
      run || submittedInput !== undefined
        ? await loadReconnectInputSnapshot(
            client,
            threadId,
            runId,
            run ?? undefined,
            values,
            signal,
            submittedInput,
          )
        : undefined;
    return { run, values: snapshot ?? values };
  } catch (error) {
    signal?.throwIfAborted();
    if (isDisconnectError(error)) return undefined;
    clearReconnectRun(threadId, runId);
    throw new StreamDisconnectedError(error);
  }
}

async function* recoverStreamReplayGaps({
  client,
  threadId,
  expectedRunId,
  initialStream,
  resume,
  signal,
  reconnectRun,
  submittedInput,
}: {
  client: LangGraphClient;
  threadId: string | null | undefined;
  expectedRunId: () => string | undefined;
  initialStream: AsyncIterable<StreamPart>;
  resume: (runId: string, lastEventId?: string) => AsyncIterable<StreamPart>;
  signal?: AbortSignal;
  reconnectRun?: Awaited<ReturnType<LangGraphClient["runs"]["get"]>>;
  submittedInput?: unknown;
}): AsyncGenerator<StreamPart> {
  let stream = initialStream;
  let recoveryAttempts = 0;
  let reconnectAttempts = 0;
  let disconnectError: unknown;
  let lastEventId: string | undefined;
  // Whether the view shows a part of the reply, or a gap took it away.
  let started = false;
  let ended = false;

  while (true) {
    let gap: StreamReplayGapData | undefined;
    let empty = true;
    try {
      for await (const entry of stream) {
        empty &&= !["messages", "values"].includes(entry.event);
        disconnectError = undefined;
        if (entry.event === "gap") {
          gap = parseStreamReplayGap(entry.data);
          break;
        }
        if (entry.id && entry.id !== lastEventId) {
          started = true;
          lastEventId = entry.id;
          reconnectAttempts = 0;
        }
        yield entry;
        // The reply is complete, even if the connection drops before it closes.
        ended = entry.event === "end";
        if (ended && (recoveryAttempts === 0 || !started)) return;
        if (ended) {
          reconnectAttempts = 0;
          break;
        }
      }
      // Only `end` finishes a reply, and a gap is handled below. A proxy or a
      // server shutdown can also close the response in the middle of one, or
      // before its first part. After a gap the view still misses the part that
      // was lost in it.
      if (
        !gap &&
        (started || recoveryAttempts > 0 || (empty && expectedRunId())) &&
        !signal?.aborted
      ) {
        started = true;
        throw new TypeError("The connection closed before the reply finished.");
      }
    } catch (error) {
      const runId = expectedRunId();
      if (
        typeof window === "undefined" ||
        signal?.aborted ||
        !threadId ||
        !runId ||
        !(
          started ||
          // The connection can break before the first part of a new reply, or
          // of the rest after a gap.
          ((submittedInput !== undefined || recoveryAttempts > 0) &&
            isDisconnectError(error)) ||
          ((submittedInput !== undefined || reconnectRun) &&
            isInactiveRunStreamError(error))
        )
      ) {
        throw error;
      }
      started = true;
      disconnectError ??= error;
      // Trying again cannot fix an event that was stored broken, and a stream
      // that another worker or a restarted Gateway cannot send stays that way.
      const canResume =
        !ended && isDisconnectError(error) && !(error instanceof SyntaxError);
      // Go on until the saved reply is on screen: resume if possible, and
      // otherwise wait for the run to end.
      while (!canResume || reconnectAttempts > 0) {
        const saved = await loadSavedReply(
          client,
          threadId,
          runId,
          signal,
          submittedInput,
        ).catch((cause: unknown) => {
          if (ended && !signal?.aborted) return undefined;
          throw cause;
        });
        if (saved) {
          clearReconnectRun(threadId, runId);
          if (hasReply(saved.values)) {
            yield { event: "values", data: saved.values };
          }
          if (
            ended ||
            (saved.run && !["error", "timeout"].includes(saved.run.status))
          ) {
            return;
          }
          throw new StreamDisconnectedError(
            Reflect.get(Object(saved.run), "error") ?? disconnectError,
          );
        }
        // The reply is on screen, except for what the gap took.
        if (ended && reconnectAttempts > 1) return;
        await waitForStreamRetry(reconnectAttempts, signal);
        reconnectAttempts += 1;
        if (canResume) break;
      }
      reconnectAttempts ||= 1;
      stream = resume(runId, lastEventId);
      continue;
    }

    if (!gap) {
      return;
    }

    const runId = expectedRunId() ?? gap.run_id;
    if (!threadId || gap.run_id !== runId) {
      throw new Error(
        "Stream replay gap does not match the active thread run.",
      );
    }
    if (recoveryAttempts >= MAX_STREAM_GAP_RECOVERIES) {
      throw new StreamReplayGapError(gap, recoveryAttempts);
    }
    recoveryAttempts += 1;

    // The SDK would otherwise ignore an unknown `gap` event and report a
    // normal finish. Surface a custom control event to DeerFlow's hook, reload
    // durable values, then resume after the retained tail when it exists
    // (or rejoin without a cursor if the buffer is empty).
    clearReconnectRun(threadId, runId);
    yield {
      event: "custom",
      data: { type: "stream_replay_gap", ...gap },
    };

    let durableState: Awaited<ReturnType<typeof client.threads.getState>>;
    for (let attempt = 1; ; attempt += 1) {
      try {
        durableState = await loadSavedState(client, threadId, signal);
        break;
      } catch (error) {
        if (error instanceof Error && error.name === "AbortError") {
          throw error;
        }
        // Keep trying: only the saved state has the part inside the gap.
        if (typeof window === "undefined" || !isDisconnectError(error)) {
          throw new StreamReplayGapError(gap, recoveryAttempts, error);
        }
        await waitForStreamRetry(attempt, signal);
      }
    }
    if (durableState.values != null) {
      // A gap can arrive after the initial hydration frame but before the
      // input reaches the checkpoint. Rebuild the snapshot from submitted or
      // saved run input so recovery cannot overwrite the human message.
      const recoveredSnapshot =
        reconnectRun || submittedInput !== undefined
          ? await loadReconnectInputSnapshot(
              client,
              threadId,
              runId,
              reconnectRun,
              durableState.values,
              signal,
              submittedInput,
            )
          : undefined;
      yield {
        event: "values",
        data: recoveredSnapshot ?? durableState.values,
      };
    }

    rememberReconnectRun(threadId, runId);
    started ||= lastEventId !== undefined;
    lastEventId = gap.latest_available_event_id ?? undefined;
    stream = resume(runId, lastEventId);
  }
}

async function* handleInactiveRunStream({
  threadId,
  expectedRunId,
  stream,
}: {
  threadId: string | null | undefined;
  expectedRunId: () => string | undefined;
  stream: AsyncIterable<StreamPart>;
}): AsyncGenerator<StreamPart> {
  try {
    yield* stream;
  } catch (error) {
    const runId = expectedRunId();
    if (runId && isInactiveRunStreamError(error)) {
      clearReconnectRun(threadId, runId);
      return;
    }
    throw error;
  }
}

// The SDK also emits an event that a closed connection cut short, with the ID
// of the event before it. Every whole event ends with an empty line, so without
// one the connection counts as lost.
function failCutEvent(response: Response, onData?: () => void): Response {
  if (!response.headers.get("Content-Type")?.includes("text/event-stream")) {
    return response;
  }
  let tail = "";
  const body = response.body?.pipeThrough(
    new TransformStream<Uint8Array, Uint8Array>({
      transform(chunk, controller) {
        onData?.();
        tail = (tail + String.fromCharCode(...chunk.slice(-4))).slice(-4);
        controller.enqueue(chunk);
      },
      flush(controller) {
        if (tail && !/\n\r?\n$/.test(tail)) {
          controller.error(new TypeError("The connection closed in an event."));
        }
      },
    }),
  );
  return new Response(body, response);
}

// Limits the wait for a stream to start, not a reply that is already streaming.
async function fetchStream(
  fetchFn: typeof fetch,
  ...[input, init]: Parameters<typeof fetch>
): Promise<Response> {
  const { limit, stop } = limitWait(init?.signal);
  const response = await fetchFn(input, {
    ...init,
    // Firefox held this back while another page still read the same reply.
    cache: "no-store",
    signal: limit.signal,
  });
  return failCutEvent(response, stop);
}

// Reuse the SDK's retry budget, backoff and HTTP error handling for recovery
// requests that have already been prepared by the run-creation client.
class StreamRecoveryClient extends RunsClient {
  fetchWithRetries(...args: Parameters<typeof fetch>): Promise<Response> {
    return this.asyncCaller.fetch(...args);
  }
}

const failedResponseSignals = new WeakMap<Response, AbortSignal>();

// The SDK retries an aborted request with backoff, and keeps its queue slot,
// unless the error message starts with "AbortError".
async function fetchWithoutAbortRetries(
  ...args: Parameters<typeof fetch>
): Promise<Response> {
  try {
    const response = await fetch(...args);
    if (!response.ok && args[1]?.signal) {
      failedResponseSignals.set(response, args[1].signal);
    }
    return response;
  } catch (error) {
    const stopsRetries =
      error instanceof Error && error.message.startsWith("AbortError");
    if (args[1]?.signal?.aborted && !stopsRetries) {
      throw new DOMException("AbortError", "AbortError");
    }
    throw error;
  }
}

// The SDK calls this after it has read the body of a failed response and before
// it waits for the next attempt. The request can be aborted while it reads.
async function stopRetriesAfterAbort(response?: Response): Promise<boolean> {
  if (response && failedResponseSignals.get(response)?.aborted) {
    throw new DOMException("AbortError", "AbortError");
  }
  return true;
}

function createCompatibleClient(isMock?: boolean): LangGraphClient {
  if (isStaticWebsiteOnly()) {
    return createStaticClient();
  }

  const apiUrl = getLangGraphBaseURL(isMock);
  const client = new LangGraphClient({
    apiUrl,
    callerOptions: {
      // The SDK names the method only when it joins a stream.
      fetch: (...args: Parameters<typeof fetch>) =>
        args[1]?.method === "GET"
          ? fetchStream(fetchWithoutAbortRetries, ...args)
          : fetchWithoutAbortRetries(...args),
      onFailedResponseHook: stopRetriesAfterAbort,
    },
    onRequest: withGatewaySession,
  });

  // Creating a run is not idempotent. Retrying an ambiguous gateway failure
  // can create the same run more than once after the backend accepted the
  // original request. The SDK also uses this client's transport for recovery
  // GETs, which must retain normal HTTP retries (including transient 5xx).
  // Those GETs arrive already prepared by ``withGatewaySession`` below, so the
  // recovery client needs no hook of its own.
  const streamRecoveryClient = new StreamRecoveryClient({
    apiUrl,
    callerOptions: {
      fetch: (...args: Parameters<typeof fetch>) => fetchStream(fetch, ...args),
    },
  });
  const runCreationClient = new RunsClient({
    apiUrl,
    callerOptions: {
      maxRetries: 0,
      fetch: (...args: Parameters<typeof fetch>) =>
        args[1]?.method === "GET"
          ? streamRecoveryClient.fetchWithRetries(...args)
          : fetch(...args).then((response) => failCutEvent(response)),
    },
    onRequest: withGatewaySession,
  });
  const originalRunStream = runCreationClient.stream.bind(runCreationClient);
  const originalJoinStream = client.runs.joinStream.bind(client.runs);
  // Preserve the SDK's lazy AsyncIterable contract. Its StreamManager consumes
  // this return value with `for await`, so run creation still starts on first
  // iteration rather than when `runs.stream()` is called.
  client.runs.stream = async function* (threadId, assistantId, payload) {
    const sanitizedPayload = forceChatRunStreamOptions(payload);
    const originalOnRunCreated = sanitizedPayload?.onRunCreated;
    let runId: string | undefined;
    const initialStream = originalRunStream(threadId, assistantId, {
      ...sanitizedPayload,
      onRunCreated(meta) {
        runId = meta.run_id;
        originalOnRunCreated?.(meta);
      },
    });

    const recoveredStream = recoverStreamReplayGaps({
      client,
      threadId,
      expectedRunId: () => runId,
      initialStream,
      signal: streamOptionSignal(sanitizedPayload),
      reconnectRun: undefined,
      submittedInput: sanitizedPayload?.input,
      resume: (resolvedRunId, lastEventId) => {
        // Keep the recovery run id available to the shared inactive-stream
        // handler even if the SDK omitted its onRunCreated callback.
        runId = resolvedRunId;
        return originalJoinStream(threadId, resolvedRunId, {
          lastEventId,
          signal: sanitizedPayload?.signal,
          streamMode: sanitizedPayload?.streamMode,
        });
      },
    });
    yield* handleInactiveRunStream({
      threadId,
      expectedRunId: () => runId,
      stream: recoveredStream,
    });
  } as typeof client.runs.stream;

  // This client does not retry, so a failed Stop is known right away.
  const originalCancel = runCreationClient.cancel.bind(runCreationClient);
  client.runs.cancel = (async (threadId, runId, wait, action, options) => {
    try {
      return await originalCancel(threadId, runId, wait, action, {
        signal: AbortSignal.timeout(CANCEL_TIMEOUT_MS),
        ...options,
      });
    } catch (error) {
      if (isRunNotCancellableError(error)) {
        // The run already reached a terminal state, so cancelling it is a
        // no-op. Swallow the 409 so a stop click during the finish window
        // (backend flipped to ``success`` but the SSE stream hasn't drained)
        // doesn't surface as an unhandled rejection, and clear the now-stale
        // reconnect key. clearReconnectRun only removes the key when it still
        // matches this runId, so a newer run's key is never touched.
        clearReconnectRun(threadId, runId);
        return;
      }
      throw error;
    }
  }) as typeof client.runs.cancel;

  client.runs.joinStream = async function* (threadId, runId, options) {
    // Short-circuit reconnects to runs that have already finished: otherwise a
    // reload after the backend's stream bridge is reaped blocks forever on a
    // drained condition variable, pinning ``isLoading`` true so the first
    // post-reload message is routed to ``stop`` instead of ``submit``.
    const reconnectSignal = streamOptionSignal(options);
    const reconnectRun = threadId
      ? await getReconnectRun(client, threadId, runId, reconnectSignal)
      : undefined;
    if (reconnectRun && TERMINAL_RUN_STATUSES.has(reconnectRun.status)) {
      clearReconnectRun(threadId, runId);
      return;
    }
    if (threadId && reconnectRun) {
      const reconnectSnapshot = await loadReconnectInputSnapshot(
        client,
        threadId,
        runId,
        reconnectRun,
        undefined,
        reconnectSignal,
      );
      if (reconnectSnapshot) {
        // This is an internal hydration frame. The requested network stream
        // remains incremental; the SDK receives the current input before any
        // replayed messages-tuple AI/tool chunks and deduplicates it against
        // later history or stream copies by message id.
        yield { event: "values", data: reconnectSnapshot };
      }
    }
    const sanitizedOptions = forceChatRunStreamOptions(options);
    yield* handleInactiveRunStream({
      threadId,
      expectedRunId: () => runId,
      stream: recoverStreamReplayGaps({
        client,
        threadId,
        expectedRunId: () => runId,
        initialStream: originalJoinStream(threadId, runId, sanitizedOptions),
        signal: reconnectSignal,
        reconnectRun,
        resume: (resolvedRunId, lastEventId) =>
          originalJoinStream(threadId, resolvedRunId, {
            ...sanitizedOptions,
            lastEventId,
          }),
      }),
    });
  } as typeof client.runs.joinStream;

  return client;
}

function createStaticClient(): LangGraphClient {
  const apiUrl =
    typeof window === "undefined"
      ? "http://localhost:3000"
      : window.location.origin;
  const client = new LangGraphClient({ apiUrl });

  client.threads.search = (async (query) => {
    return loadStaticDemoThreads(query);
  }) as typeof client.threads.search;

  client.threads.get = (async (threadId) => {
    return loadStaticDemoThread(threadId);
  }) as typeof client.threads.get;

  client.threads.getState = (async (threadId) => {
    return staticDemoThreadState(await loadStaticDemoThread(threadId));
  }) as typeof client.threads.getState;

  client.threads.getHistory = (async (threadId) => {
    return [staticDemoThreadState(await loadStaticDemoThread(threadId))];
  }) as typeof client.threads.getHistory;

  client.threads.update = (async (threadId) => {
    return loadStaticDemoThread(threadId);
  }) as typeof client.threads.update;

  client.runs.list = (async () => []) as typeof client.runs.list;
  client.runs.cancel = (async () => undefined) as typeof client.runs.cancel;
  client.runs.stream = async function* () {
    /* empty */
  } as typeof client.runs.stream;
  client.runs.joinStream = async function* () {
    /* empty */
  } as typeof client.runs.joinStream;

  return client as LangGraphClient<AgentThreadState>;
}

const _clients = new Map<string, LangGraphClient>();
export function getAPIClient(isMock?: boolean): LangGraphClient {
  const cacheKey = isStaticWebsiteOnly()
    ? "static"
    : isMock
      ? "mock"
      : "default";
  let client = _clients.get(cacheKey);

  if (!client) {
    client = createCompatibleClient(isMock);
    _clients.set(cacheKey, client);
  }

  return client;
}
