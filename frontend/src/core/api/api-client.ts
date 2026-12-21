"use client";

import {
  Client as LangGraphClient,
  RunsClient,
} from "@langchain/langgraph-sdk/client";

import { getLangGraphBaseURL } from "../config";
import { isStaticWebsiteOnly } from "../static-mode";
import {
  loadStaticDemoThread,
  loadStaticDemoThreads,
  staticDemoThreadState,
} from "../threads/static-demo";
import type { AgentThreadState } from "../threads/types";

import { combineAbortSignals } from "./abort";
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
export const TERMINAL_RUN_STATUSES = new Set([
  "success",
  "error",
  "timeout",
  "interrupted",
  "waiting_for_input",
]);

// This is a rejoin budget: the original stream is not counted, so exhausting
// five recovery attempts can consume six streams in total.
const MAX_STREAM_GAP_RECOVERIES = 5;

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

// Synthetic prompts participate in display and deduplication, but are
// not evidence of the prefix that survived checkpoint compaction.
const restoredInputs = new WeakSet<object>();

export function isRestoredInput(message: object) {
  return restoredInputs.has(message);
}

// Keep checkpoint identity off the wire and out of graph values. Only
// recovery frames from this adapter can carry a full state observation.
const recoveryFrames = new WeakMap<
  object,
  {
    id: string;
    idle: boolean;
    createdAt?: string;
  }
>();

export function recoveryCheckpoint(values: unknown) {
  return values && typeof values === "object"
    ? recoveryFrames.get(values)
    : undefined;
}

export async function readRecoveryState(
  client: LangGraphClient,
  threadId: string,
  signal?: AbortSignal,
) {
  const state = await client.threads.getState<AgentThreadState>(
    threadId,
    undefined,
    { signal },
  );
  const values = state.values;
  if (!values || typeof values !== "object") return values;
  const id: unknown =
    Reflect.get(state, "checkpoint_id") ?? state.checkpoint?.checkpoint_id;
  if (typeof id === "string" && id)
    recoveryFrames.set(values, {
      id,
      idle: state.next?.length === 0 && !state.tasks?.length,
      createdAt: state.created_at ?? undefined,
    });

  // Unlike /history, /state can return the message-to-run index only
  // in metadata. Restore exact AI ownership before inserting the prompt.
  const owners: unknown = state.metadata?.run_message_ids;
  if (owners && typeof owners === "object" && Array.isArray(values.messages)) {
    values.messages = values.messages.map((message) => {
      if (
        message?.type !== "ai" ||
        !message.id ||
        !Object.hasOwn(owners, message.id)
      )
        return message;
      const owner: unknown = Reflect.get(owners, message.id);
      return typeof owner === "string" && owner
        ? { ...message, run_id: owner }
        : message;
    });
  }
  return values;
}

function checkStreamAbort(signal?: AbortSignal) {
  if (signal?.aborted)
    throw signal.reason ?? new DOMException("Aborted", "AbortError");
}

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
      durableValues ?? (await readRecoveryState(client, threadId, signal));
    const normalizedDurableValues =
      typeof resolvedDurableValues === "object" &&
      resolvedDurableValues !== null
        ? resolvedDurableValues
        : {};
    const durableMessages = Array.isArray(
      Reflect.get(normalizedDurableValues, "messages"),
    )
      ? (Reflect.get(normalizedDurableValues, "messages") as unknown[])
      : [];
    const seenIds = new Set(
      durableMessages.flatMap((message) => {
        const id =
          typeof message === "object" && message !== null
            ? Reflect.get(message, "id")
            : undefined;
        return typeof id === "string" && id.length > 0 ? [id] : [];
      }),
    );
    const missing = inputMessages.filter((message) => {
      const id =
        typeof message === "object" && message !== null
          ? Reflect.get(message, "id")
          : undefined;
      if (typeof id !== "string" || id.length === 0) return true;
      if (
        seenIds.has(id) ||
        (Reflect.get(message, "type") === "human" && seenIds.has(id + "__user"))
      )
        return false;
      seenIds.add(id);
      return true;
    });
    // Compaction can drop the original prompt while retaining this run's
    // later steers and replies. Restore it before the first surviving step.
    const first = durableMessages.findIndex((message) => {
      if (!message || typeof message !== "object") return false;
      const extra: unknown = Reflect.get(message, "additional_kwargs");
      const owner: unknown =
        Reflect.get(message, "run_id") ??
        (extra && typeof extra === "object"
          ? Reflect.get(extra, "run_id")
          : undefined);
      return owner === runId;
    });
    const restored = missing.map((message: unknown) => {
      if (!message || typeof message !== "object") return message;
      const copy = { ...message };
      restoredInputs.add(copy);
      return copy;
    });
    const messages = [...durableMessages];
    messages.splice(first < 0 ? messages.length : first, 0, ...restored);
    const snapshot = {
      ...normalizedDurableValues,
      messages,
    } as ReconnectInputSnapshot;
    const checkpoint = recoveryCheckpoint(normalizedDurableValues);
    if (checkpoint) recoveryFrames.set(snapshot, checkpoint);
    return snapshot;
  } catch (error) {
    if (error instanceof Error && error.name === "AbortError") {
      throw error;
    }
    return undefined;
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
    return await client.runs.get(threadId, runId, { signal });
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

async function* recoverStreamReplayGaps({
  client,
  completed,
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
  completed?: ReadonlySet<string>;
  resume: (runId: string, lastEventId?: string) => AsyncIterable<StreamPart>;
  signal?: AbortSignal;
  reconnectRun?: Awaited<ReturnType<LangGraphClient["runs"]["get"]>>;
  submittedInput?: unknown;
}): AsyncGenerator<StreamPart> {
  let stream = initialStream;
  let recoveryAttempts = 0;

  while (true) {
    let gap: StreamReplayGapData | undefined;
    for await (const entry of stream) {
      if (entry.event === "gap") {
        gap = parseStreamReplayGap(entry.data);
        break;
      }
      yield entry;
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
    // Status polling can retire this reader while the next frame is in
    // flight. A stale gap must not reset the successor's UI or reload state.
    checkStreamAbort(signal);
    if (completed?.has(runId)) return;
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

    // The consumer may have yielded control to a status update.
    checkStreamAbort(signal);
    if (completed?.has(runId)) return;
    const durableValues = await readRecoveryState(
      client,
      threadId,
      signal,
    ).catch((error: unknown) => {
      if (error instanceof Error && error.name === "AbortError") {
        throw error;
      }
      throw new StreamReplayGapError(gap, recoveryAttempts, error);
    });
    checkStreamAbort(signal);
    if (completed?.has(runId)) return;
    if (durableValues != null) {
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
              durableValues,
              signal,
              submittedInput,
            )
          : undefined;
      checkStreamAbort(signal);
      if (completed?.has(runId)) return;
      yield {
        event: "values",
        data: recoveredSnapshot ?? durableValues,
      };
    }

    // A status read may have completed this run while its pointer was
    // absent. Neither a cancelled nor a completed stream may reclaim it.
    checkStreamAbort(signal);
    if (completed?.has(runId)) return;
    rememberReconnectRun(threadId, runId);
    stream = resume(runId, gap.latest_available_event_id ?? undefined);
  }
}

// Internal control event. The SDK treats any clean iterator return as a
// finish when history is nonempty. A remote worker's 409 or a truncated
// stream says nothing about run completion. Only this adapter can create
// an instance, so a wire-level custom event cannot impersonate the signal.
export class RunStreamEnded {
  constructor(
    readonly thread_id: string,
    readonly run_id: string,
  ) {}
}

// Rejecting keeps the SDK's last checkpoint intact. StreamManager treats
// TimeoutError as a local cancellation rather than a run failure.
export class StreamHistoryTimeout extends Error {
  override name = "TimeoutError";
}

export class RunStreamUnavailable {
  constructor(
    readonly thread_id: string,
    readonly run_id: string,
    readonly created_at?: string,
  ) {}
}

async function* handleInactiveRunStream({
  createdAt,
  completed,
  threadId,
  expectedRunId,
  stream,
}: {
  threadId: string | null | undefined;
  expectedRunId: () => string | undefined;
  stream: AsyncIterable<StreamPart>;
  createdAt?: string;
  completed?: ReadonlySet<string>;
}): AsyncGenerator<StreamPart> {
  let ended = false;
  try {
    for await (const entry of stream) {
      // Gateway publishes an error frame only after persisting terminal
      // status. The SDK breaks at that frame, before reading the final end.
      if ((entry.event === "end" || entry.event === "error") && !ended) {
        ended = true;
        const runId = expectedRunId();
        if (threadId && runId) {
          yield { event: "custom", data: new RunStreamEnded(threadId, runId) };
        }
      }
      yield entry;
      // The Gateway end frame is final even if the HTTP body stays open.
      if (completed && entry.event === "end") return;
    }
    if (ended) return;
  } catch (error) {
    if (!expectedRunId() || !isInactiveRunStreamError(error)) throw error;
  }
  const runId = expectedRunId();
  if (runId && threadId && !completed?.has(runId)) {
    clearReconnectRun(threadId, runId);
    yield {
      event: "custom",
      data: new RunStreamUnavailable(threadId, runId, createdAt),
    };
  }
}

// Reuse the SDK's retry budget, backoff and HTTP error handling for recovery
// requests that have already been prepared by the run-creation client.
class StreamRecoveryClient extends RunsClient {
  fetchWithRetries(...args: Parameters<typeof fetch>): Promise<Response> {
    return this.asyncCaller.fetch(...args);
  }
}

function createCompatibleClient(
  isMock?: boolean,
  completed?: ReadonlySet<string>,
): LangGraphClient {
  if (isStaticWebsiteOnly()) {
    return createStaticClient();
  }

  const apiUrl = getLangGraphBaseURL(isMock);
  const client = new LangGraphClient({
    apiUrl,
    onRequest: withGatewaySession,
  });

  // Creating a run is not idempotent. Retrying an ambiguous gateway failure
  // can create the same run more than once after the backend accepted the
  // original request. The SDK also uses this client's transport for recovery
  // GETs, which must retain normal HTTP retries (including transient 5xx).
  // Those GETs arrive already prepared by ``withGatewaySession`` below, so the
  // recovery client needs no hook of its own.
  const streamRecoveryClient = new StreamRecoveryClient({ apiUrl });
  const runCreationClient = new RunsClient({
    apiUrl,
    callerOptions: {
      maxRetries: 0,
      fetch: (...args: Parameters<typeof fetch>) =>
        args[1]?.method === "GET"
          ? streamRecoveryClient.fetchWithRetries(...args)
          : fetch(...args),
    },
    onRequest: withGatewaySession,
  });
  // The SDK serializes new streams behind the previous stream's history
  // refresh. Only bound that refresh. A mount or manual read is independent.
  let refreshThread: string | null | undefined;
  if (completed) {
    const getHistory = client.threads.getHistory.bind(client.threads);
    client.threads.getHistory = async <T>(
      threadId: string,
      options?: Parameters<typeof getHistory>[1],
    ) => {
      if (threadId !== refreshThread || options?.signal)
        return getHistory<T>(threadId, options);
      refreshThread = undefined;
      const controller = new AbortController();
      let timer: ReturnType<typeof setTimeout> | undefined;
      const timeout = new Promise<never>((_, reject) => {
        timer = setTimeout(() => {
          reject(new StreamHistoryTimeout());
          controller.abort(
            new DOMException("AbortError: SDK history timeout", "AbortError"),
          );
        }, 45_000);
      });
      try {
        return await Promise.race([
          getHistory<T>(threadId, { ...options, signal: controller.signal }),
          timeout,
        ]);
      } finally {
        clearTimeout(timer);
      }
    };
  }
  // Returning from the SDK iterator only releases its reader lock. Close
  // each observer-owned response on end, replay gap or early consumer exit.
  // Keep the parent signal alive for the next request and history refresh.
  async function* readStream(
    parent: AbortSignal | undefined,
    open: (signal?: AbortSignal) => AsyncIterable<StreamPart>,
  ): AsyncGenerator<StreamPart> {
    if (!completed) {
      yield* open(parent);
      return;
    }
    const controller = new AbortController();
    const signal = combineAbortSignals(parent, controller.signal);
    try {
      yield* open(signal);
    } finally {
      controller.abort();
    }
  }
  const originalRunStream = runCreationClient.stream.bind(runCreationClient);
  const originalJoinStream = client.runs.joinStream.bind(client.runs);
  // Preserve the SDK's lazy AsyncIterable contract. Its StreamManager consumes
  // this return value with `for await`, so run creation still starts on first
  // iteration rather than when `runs.stream()` is called.
  client.runs.stream = async function* (threadId, assistantId, payload) {
    const sanitizedPayload = forceChatRunStreamOptions(payload);
    const originalOnRunCreated = sanitizedPayload?.onRunCreated;
    let runId: string | undefined;
    const parent = streamOptionSignal(sanitizedPayload);
    const initialStream = readStream(parent, (signal) =>
      originalRunStream(threadId, assistantId, {
        ...sanitizedPayload,
        signal,
        onRunCreated(meta) {
          runId = meta.run_id;
          originalOnRunCreated?.(meta);
        },
      }),
    );

    const recoveredStream = recoverStreamReplayGaps({
      client,
      completed,
      threadId,
      expectedRunId: () => runId,
      initialStream,
      signal: parent,
      reconnectRun: undefined,
      submittedInput: sanitizedPayload?.input,
      resume: (resolvedRunId, lastEventId) => {
        // Keep the recovery run id available to the shared inactive-stream
        // handler even if the SDK omitted its onRunCreated callback.
        runId = resolvedRunId;
        return readStream(parent, (signal) =>
          originalJoinStream(threadId, resolvedRunId, {
            lastEventId,
            signal,
            streamMode: sanitizedPayload?.streamMode,
          }),
        );
      },
    });
    yield* handleInactiveRunStream({
      threadId,
      expectedRunId: () => runId,
      completed,
      stream: recoveredStream,
    });
    refreshThread = threadId;
  } as typeof client.runs.stream;

  const originalCancel = client.runs.cancel.bind(client.runs);
  client.runs.cancel = (async (threadId, runId, wait, action, options) => {
    try {
      return await originalCancel(threadId, runId, wait, action, options);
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

  const join = async function* (threadId, runId, options) {
    // Short-circuit reconnects to runs that have already finished: otherwise a
    // reload after the backend's stream bridge is reaped blocks forever on a
    // drained condition variable, pinning ``isLoading`` true so the first
    // post-reload message is routed to ``stop`` instead of ``submit``.
    const sanitizedOptions = forceChatRunStreamOptions(options);
    const reconnectSignal = streamOptionSignal(options);
    if (completed?.has(runId)) return;
    const reconnectRun = threadId
      ? await getReconnectRun(client, threadId, runId, reconnectSignal)
      : undefined;
    // The preflight and optional input snapshot can both finish after a
    // newer status read has already retired this stream.
    checkStreamAbort(reconnectSignal);
    if (
      completed?.has(runId) ||
      (reconnectRun && TERMINAL_RUN_STATUSES.has(reconnectRun.status))
    ) {
      clearReconnectRun(threadId, runId);
      if (threadId)
        yield { event: "custom", data: new RunStreamEnded(threadId, runId) };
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
      checkStreamAbort(reconnectSignal);
      if (completed?.has(runId)) return;
      if (reconnectSnapshot) {
        // This is an internal hydration frame. The requested network stream
        // remains incremental; the SDK receives the current input before any
        // replayed messages-tuple AI/tool chunks and deduplicates it against
        // later history or stream copies by message id.
        yield { event: "values", data: reconnectSnapshot };
      }
    }
    if (completed?.has(runId)) return;
    yield* handleInactiveRunStream({
      threadId,
      expectedRunId: () => runId,
      // The list may never contain the run we just rejoined.
      createdAt:
        reconnectRun?.thread_id === threadId && reconnectRun?.run_id === runId
          ? reconnectRun.created_at
          : undefined,
      completed,
      stream: recoverStreamReplayGaps({
        client,
        completed,
        threadId,
        expectedRunId: () => runId,
        initialStream: readStream(reconnectSignal, (signal) =>
          originalJoinStream(threadId, runId, { ...sanitizedOptions, signal }),
        ),
        signal: reconnectSignal,
        reconnectRun,
        resume: (resolvedRunId, lastEventId) =>
          readStream(reconnectSignal, (signal) =>
            originalJoinStream(threadId, resolvedRunId, {
              ...sanitizedOptions,
              signal,
              lastEventId,
            }),
          ),
      }),
    });
  } as typeof client.runs.joinStream;
  client.runs.joinStream = async function* (threadId, runId, options) {
    // Every clean return, including retirement during hydration, triggers
    // SDK onSuccess. Errors and interrupted iteration skip the refresh.
    yield* join(threadId, runId, options);
    refreshThread = threadId;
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
export function getAPIClient(
  isMock?: boolean,
  completed?: ReadonlySet<string>,
): LangGraphClient {
  // An SDK stream belongs to one mounted observer. Never retain its
  // completed run IDs on the shared REST client.
  if (completed) return createCompatibleClient(isMock, completed);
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
