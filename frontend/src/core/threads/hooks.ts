import type {
  AIMessage,
  Message,
  Run,
  ThreadState,
} from "@langchain/langgraph-sdk";
import type { ThreadsClient } from "@langchain/langgraph-sdk/client";
import { useStream } from "@langchain/langgraph-sdk/react";
import {
  focusManager,
  type QueryClient,
  type InfiniteData,
  type QueryFilters,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import {
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { toast } from "sonner";

import type { PromptInputMessage } from "@/components/ai-elements/prompt-input";
import { getToolCalls } from "@/core/messages/tool-calls";

import { getAPIClient } from "../api";
import { combineAbortSignals } from "../api/abort";
import {
  clearReconnectRun,
  isRestoredInput,
  recoveryCheckpoint,
  readRecoveryState,
  StreamHistoryTimeout,
  RunStreamEnded,
  RunStreamUnavailable,
  TERMINAL_RUN_STATUSES,
} from "../api/api-client";
import { GatewayApiError } from "../api/errors";
import { fetch } from "../api/fetcher";
import { AuthQueryScopeContext } from "../auth/query-scope";
import { getBackendBaseURL } from "../config";
import {
  buildWorkerReferenceMetadata,
  readWorkerReferences,
  shiftWorkerReferenceSpans,
  WORKER_REFERENCES_KWARG,
  type WorkerReferencePayload,
} from "../coordination/references";
import { useRunInputsEnabled } from "../features";
import { useI18n } from "../i18n/hooks";
import type { Locale } from "../i18n/locale";
import type { Translations } from "../i18n/locales";
import {
  extractHitlApprovalRequests,
  type HitlApprovalRequest,
  type HitlApprovalResponse,
} from "../messages/human-input";
import { getMessageRunId, parseRunStartTime } from "../messages/run-duration";
import { isErrorToolMessage } from "../messages/tool-error";
import { indexToolResults } from "../messages/tool-result";
import {
  extractContentFromMessage,
  hasToolCalls,
  isHiddenFromUIMessage,
} from "../messages/utils";
import type { FileInMessage } from "../messages/utils";
import type { InputMode, ReasoningEffortValue } from "../models/reasoning";
import { PROJECTS_QUERY_KEY } from "../projects/api";
import type { LocalSettings } from "../settings";
import { getThreadEffortOverride } from "../settings/store";
import { isSidecarThread, SIDECAR_METADATA_KEY } from "../sidecar/thread";
import { useSubtaskContext, useUpdateSubtask } from "../tasks/context";
import { taskEventToSubtaskUpdate } from "../tasks/lifecycle";
import { messageToStep } from "../tasks/steps";
import { promptInputFilePartToFile, uploadFiles } from "../uploads";
import {
  AttachmentUploadError,
  type AttachmentUploadSession,
} from "../uploads/attachment-upload-session";
import { uuid } from "../utils/uuid";

import {
  branchThreadFromTurn,
  fetchThreadTokenUsage,
  moveThreadToProject,
  patchThreadMetadata,
  searchThreadsByArchive,
  type ThreadMetadataPatch,
} from "./api";
import {
  dedupeMessagesByIdentity,
  groupCheckpointTaskResults,
  insertByTrustedSeq,
  isStaleTaskPlaceholder,
  isUnmarkedTaskInput,
  isValidMessageSeq,
  MESSAGE_SEQ_KEY,
  mergeMessages,
  messageIdentity,
  taskRunId,
  trustedMessageSeq,
} from "./message-order";
import {
  fetchRunInputState,
  fetchRunInputs,
  runInputsKey,
  submitRunInput,
  type RunInput,
  type RunInputMode,
} from "./run-inputs";
import {
  hasRenderedThreadStateUpdate,
  reduceThreadStateUpdates,
} from "./stream-state";
import {
  buildThreadsSearchQueryOptions,
  DEFAULT_THREAD_SEARCH_PARAMS,
  filterThreadSearchResults,
  THREAD_SEARCH_REFETCH_INTERVAL_MS,
  type ThreadSearchParams,
} from "./thread-search-query";
import {
  retainThreadTokenUsagePlaceholder,
  threadTokenUsageQueryKey,
  threadTokenUsageToTokenUsage,
} from "./token-usage";
import {
  approvalsKey,
  combineNativeApprovals,
  fetchToolApprovals,
  submitLiveApproval,
  useToolApprovalFeature,
} from "./tool-approvals";
import type {
  AgentThread,
  AgentThreadState,
  AppRun,
  RunMessage,
  ThreadTokenUsageResponse,
} from "./types";
import {
  THREAD_PINNED_METADATA_KEY,
  THREAD_PROJECT_METADATA_KEY,
} from "./utils";

export type ThreadStreamOptions = {
  threadId?: string | null | undefined;
  displayThreadId?: string | null | undefined;
  /**
   * Assistant identity sent to the Gateway for run admission and execution.
   * Default-chat and sidecar callers use the lead agent; custom-agent pages
   * pass their stable agent name so server-side capability checks see the same
   * assistant that the runtime loads from the request context.
   */
  assistantId?: string;
  context: LocalSettings["context"];
  isMock?: boolean;
  /**
   * The thread never shows in thread lists, as with a side chat. Its runs then
   * do not write the run-created "New chat" row into the cached lists. Those
   * caches drop hidden threads only when they fetch, so a written row would
   * offer the thread in the conversation pickers until the next refetch.
   */
  hiddenFromThreadLists?: boolean;
  onSend?: (threadId: string) => void;
  onStart?: (threadId: string, runId: string) => void;
  onFinish?: (state: AgentThreadState) => void;
  /** REST detail fallback for reloads and other tabs; live uses thread.interrupt. */
  restInterrupts?: unknown;
  restInterruptsLoading?: boolean;
  restInterruptsError?: boolean;
  restInterruptsUpdatedAt?: number;
};

export type SendMessageOptions = {
  /** Selection for this send, including an explicit clear of stale effort. */
  resolvedSelection?: {
    model_name: string;
    mode: InputMode;
    reasoning_effort: ReasoningEffortValue | undefined;
  };
  attachmentUploads?: AttachmentUploadSession;
  additionalKwargs?: Record<string, unknown>;
  additionalInputMessages?: Message[];
  /**
   * Thread IDs of conversations the user attached for this run. They ride in
   * `context.conversation_references`, which the Gateway consumes at admission;
   * the LangGraph SDK drops unknown top-level body fields, so the top-level
   * request field is not reachable from here. Display metadata for the
   * transcript travels separately in `additionalKwargs`.
   */
  conversationReferences?: string[];
  /**
   * Invoked exactly once when the send is genuinely dispatched: after the
   * in-flight guard and after any attachments upload, right before the run is
   * submitted. It never fires for a dropped send or one whose attachments fail
   * to prepare or upload, so callers can safely perform one-time cleanup (e.g.
   * clearing quoted references) without losing state a retry still needs.
   * The guarantee ends at dispatch: a run that fails afterwards does not
   * reject `thread.submit` (the SDK reports it through the stream's
   * `onError`), so the send resolves and the composer is cleared as a whole.
   */
  onSent?: () => void;
  /** The SDK resolves submit even for an explicit pre-admission rejection. */
  onAdmission?: (accepted: boolean) => void;
};

export const THREAD_RUN_RECURSION_LIMIT = 1000;
export const HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS = 10_000;

type PausedRunContext = {
  extraContext?: Record<string, unknown>;
  conversationReferences?: string[];
};

type PendingApprovalSubmission = {
  threadId: string;
  requestId: string;
  requestIds: string[];
  resolve: (accepted: boolean) => void;
  timeout: number | undefined;
};

const APPROVAL_NODE = "HitlApprovalMiddleware.after_model";

export function deriveHitlApprovalState({
  liveInterrupt,
  restInterrupts,
  historyLoading,
  restInterruptsError = false,
  pendingApprovalRun = false,
  next,
  answeredRequestIds,
}: {
  liveInterrupt: unknown;
  restInterrupts?: unknown;
  historyLoading: boolean;
  restInterruptsError?: boolean;
  pendingApprovalRun?: boolean;
  next: readonly string[];
  answeredRequestIds: ReadonlySet<string>;
}) {
  const requests = extractHitlApprovalRequests([
    ...extractHitlApprovalRequests(liveInterrupt),
    ...extractHitlApprovalRequests(restInterrupts),
  ]);
  const pendingRequests = requests.filter(
    (request) => !answeredRequestIds.has(request.request_id),
  );
  return {
    requests: combineNativeApprovals(pendingRequests),
    hasPendingApproval:
      pendingRequests.length > 0 ||
      ((historyLoading || restInterruptsError) &&
        (pendingApprovalRun || next.includes(APPROVAL_NODE))),
  };
}

export function buildHitlApprovalSubmitOptions({
  threadId,
  settings,
  responses,
  extraContext,
  conversationReferences,
}: {
  threadId: string;
  settings: LocalSettings["context"];
  responses: HitlApprovalResponse[];
} & PausedRunContext) {
  return {
    threadId,
    // The SDK otherwise injects the pre-interrupt history head in this window.
    checkpoint: null,
    command: { resume: { responses } },
    streamMode: ["values" as const],
    streamResumable: true,
    config: { recursion_limit: THREAD_RUN_RECURSION_LIMIT },
    context: buildRunContext({
      settings,
      threadId,
      extraContext,
      conversationReferences,
    }),
  };
}

type ThreadDeleteClient = {
  threads: {
    delete: (threadId: string) => Promise<unknown>;
    search: (query: Record<string, unknown>) => Promise<AgentThread[]>;
  };
};

type ThreadSidecarSearchClient = {
  threads: {
    search: (query: Record<string, unknown>) => Promise<AgentThread[]>;
  };
};

type RegeneratePrepareResponse = {
  input: Partial<AgentThreadState>;
  checkpoint: {
    checkpoint_ns: string;
    checkpoint_id: string;
    checkpoint_map: Record<string, unknown> | null;
  };
  metadata: Record<string, unknown>;
  target_run_id: string;
};

type EditRegeneratePrepareResponse = RegeneratePrepareResponse & {
  replacement_human_message_id: string;
  source_message_ids: string[];
};

export type PendingPreparedReplayMask = {
  kind: "regenerate" | "edit";
  targetRunId: string;
  supersededMessageIds: string[];
  replacementHumanMessageId?: string;
};

export type ToolResultStatus = "pending" | "success" | "error";

export function getToolResultStatus(
  messages: Message[],
  toolName: string,
): ToolResultStatus {
  let latestToolCallId: string | undefined;
  let latestToolCallIndex = -1;
  for (const [messageIndex, message] of messages.entries()) {
    if (message.type !== "ai") {
      continue;
    }
    for (const toolCall of getToolCalls(message)) {
      if (toolCall.name === toolName && toolCall.id) {
        latestToolCallId = toolCall.id;
        latestToolCallIndex = messageIndex;
      }
    }
  }

  const results = latestToolCallId
    ? (indexToolResults(messages).get(latestToolCallIndex) ?? [])
    : messages;
  for (let index = results.length - 1; index >= 0; index -= 1) {
    const message = results[index];
    if (message?.type !== "tool") {
      continue;
    }
    const matches = latestToolCallId
      ? message.tool_call_id === latestToolCallId
      : message.name === toolName;
    if (matches) {
      return isErrorToolMessage(message) ? "error" : "success";
    }
  }

  return "pending";
}

export function hasToolResult(messages: Message[], toolName: string): boolean {
  return getToolResultStatus(messages, toolName) !== "pending";
}

/**
 * `additional_kwargs` of this turn's visible human message. The optimistic
 * display copy (before and after the upload) and the submitted message all
 * build it here, so caller metadata such as quotes and conversation
 * references stays on the bubble through the upload. Files staged out-of-band
 * (e.g. a project document attached to this thread and carried in
 * ``additionalKwargs.files``) ride alongside ``files`` instead of being
 * overwritten by them.
 */
export function buildHumanMessageAdditionalKwargs(
  additionalKwargs: Record<string, unknown> | undefined,
  files: FileInMessage[],
): Record<string, unknown> {
  const stagedFiles = Array.isArray(additionalKwargs?.files)
    ? (additionalKwargs.files as FileInMessage[])
    : [];
  const allFiles = [...stagedFiles, ...files];
  return {
    ...additionalKwargs,
    ...(allFiles.length > 0 ? { files: allFiles } : {}),
  };
}

export function buildThreadSubmitMessages({
  text,
  additionalKwargs,
  additionalInputMessages = [],
  filesForSubmit = [],
  humanMessageId,
}: {
  text: string;
  additionalKwargs?: Record<string, unknown>;
  additionalInputMessages?: Message[];
  filesForSubmit?: FileInMessage[];
  /**
   * Client-generated id for the visible human message. The optimistic display
   * copy and the actual submit share it, so the server echo (`<id>__user`)
   * confirms the exact message the user already sees.
   */
  humanMessageId?: string;
}): Message[] {
  return [
    ...additionalInputMessages,
    {
      type: "human",
      ...(humanMessageId ? { id: humanMessageId } : {}),
      content: [
        {
          type: "text",
          text,
        },
      ],
      additional_kwargs: buildHumanMessageAdditionalKwargs(
        additionalKwargs,
        filesForSubmit,
      ),
    } as Message,
  ];
}

/**
 * Run context sent with `thread.submit`. Both submit paths (send, and the
 * regenerate/edit replay) build it here so the client half of the Gateway
 * contract stays in one place: conversation references travel only as a plain
 * `string[]` under `context.conversation_references`, only when the caller
 * attached them, and never from local settings. A stray key in settings is
 * dropped rather than forwarded, so a stale value can never grant access.
 * `client_timezone` carries the browser's zone (scheduled-task default only).
 * `locale` carries the live UI language and overrides any saved value.
 */
export function buildRunContext({
  settings,
  threadId,
  locale,
  extraContext,
  conversationReferences,
}: {
  settings: LocalSettings["context"];
  threadId: string;
  locale?: Locale;
  extraContext?: Record<string, unknown>;
  conversationReferences?: string[];
}): Record<string, unknown> {
  const ownedSettings = Object.fromEntries(
    Object.entries(settings).filter(
      ([key]) => key !== "conversation_references",
    ),
  );
  const explicitThinking =
    typeof extraContext?.thinking_enabled === "boolean"
      ? extraContext.thinking_enabled
      : undefined;
  const explicitEffort =
    typeof extraContext?.reasoning_effort === "string"
      ? extraContext.reasoning_effort
      : getThreadEffortOverride(threadId);
  // Older Gateways read the flat values. New ones can distinguish mode
  // presets from a separate choice, even when both say "high".
  const modeDefaultFields: string[] = [];
  if (explicitThinking === undefined)
    modeDefaultFields.push("thinking_enabled");
  if (explicitEffort === undefined) modeDefaultFields.push("reasoning_effort");
  return {
    ...extraContext,
    ...ownedSettings,
    ...(typeof extraContext?.model_name === "string"
      ? { model_name: extraContext.model_name }
      : {}),
    ...(conversationReferences?.length
      ? { conversation_references: [...conversationReferences] }
      : {}),
    mode_default_fields: modeDefaultFields,
    thinking_enabled: explicitThinking ?? settings.mode !== "flash",
    is_plan_mode: settings.mode === "pro" || settings.mode === "ultra",
    subagent_enabled: settings.mode === "ultra",
    reasoning_effort:
      explicitEffort ??
      settings.reasoning_effort ??
      (settings.mode === "ultra"
        ? "high"
        : settings.mode === "pro"
          ? "medium"
          : settings.mode === "thinking"
            ? "low"
            : undefined),
    thread_id: threadId,
    ...(locale ? { locale } : {}),
    ...clientTimezoneContext(),
  };
}

/**
 * The browser's IANA zone as `context.client_timezone`. The Gateway reads it
 * only to offer a default zone when a chat creates a scheduled task; it never
 * reaches the model's context. Omitted when the browser cannot tell.
 */
function clientTimezoneContext(): { client_timezone?: string } {
  try {
    const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    return typeof timeZone === "string" && timeZone.length > 0
      ? { client_timezone: timeZone }
      : {};
  } catch {
    return {};
  }
}

// Stable identity for "no optimistic messages" so the merged-messages memo
// below is not invalidated by a fresh empty array on every render.
const EMPTY_MESSAGES: Message[] = [];
const EMPTY_RUN_MESSAGES: RunMessage[] = [];
const EMPTY_MESSAGE_IDENTITIES: readonly string[] = [];
const EMPTY_MESSAGE_IDENTITIES_SET: ReadonlySet<string> = new Set<string>();
const ACTIVE_RUN_STATUSES = new Set(["pending", "running"]);
const ACTIVE_RUN_REJOIN_RETRY_DELAYS_MS = [1_000, 2_000] as const;
const MAX_ACTIVE_RUN_REJOIN_ATTEMPTS =
  ACTIVE_RUN_REJOIN_RETRY_DELAYS_MS.length + 1;
const UNFOLLOWED_ACTIVE_RUN_POLL_MS = 2_000;
const POLLING_READ_TIMEOUT_MS = 45_000;

function observedRunKey(threadId: string, runId: string) {
  return ["observed-run", threadId, runId] as const;
}

// React Query shares a pending request across interval ticks. A stalled
// request must release its slot before a later poll can reach the Gateway.
function useRunPollingDeadline(
  threadId: string | null | undefined,
  enabled: boolean,
  {
    isFetching,
    dataUpdatedAt,
    errorUpdatedAt,
  }: { isFetching: boolean; dataUpdatedAt: number; errorUpdatedAt: number },
  runId?: string,
) {
  const client = useQueryClient();
  useEffect(() => {
    if (!enabled || !threadId || !isFetching) return;
    const filters = {
      queryKey: runId ? observedRunKey(threadId, runId) : ["thread", threadId],
      exact: true,
    };
    const timer = setTimeout(() => {
      // A stale running row must allow the independent ID check. Detail
      // reads retry independently and can retain their prior status.
      void client.cancelQueries(filters, { revert: !!runId });
    }, POLLING_READ_TIMEOUT_MS);
    return () => clearTimeout(timer);
  }, [
    client,
    dataUpdatedAt,
    enabled,
    errorUpdatedAt,
    isFetching,
    runId,
    threadId,
  ]);
}

function useObservedRun(
  threadId: string | null | undefined,
  runId: string | undefined,
  interval: number | false,
) {
  const detail = useQuery({
    queryKey: observedRunKey(threadId ?? "", runId ?? ""),
    enabled: !!runId && !!threadId,
    queryFn: async ({ signal }) => {
      const run = await getAPIClient().runs.get(threadId!, runId!, {
        signal,
      });
      return run.thread_id === threadId && run.run_id === runId
        ? (run as AppRun)
        : null;
    },
    gcTime: 0,
    retry: false,
    refetchInterval: interval,
    refetchOnWindowFocus: false,
  });
  useRunPollingDeadline(threadId, !!runId, detail, runId);
  return detail;
}

function matchesSubmission(message: unknown, id: string) {
  if (!message || typeof message !== "object") return false;
  const value: unknown = Reflect.get(message, "id");
  return value === id || value === id + "__user";
}

type SteerReceipt = Pick<RunInput, "id" | "target_run_id"> & {
  created_at?: string;
  message_id?: string;
};

function hasAppliedInput(
  item: SteerReceipt,
  progress: AgentThreadState["applied_run_inputs"],
  messages: readonly Message[],
) {
  return (
    (progress?.run_id === item.target_run_id &&
      progress.ids.includes(item.id)) ||
    messages.some(
      (message) =>
        message.type === "human" &&
        taskRunId(message) === item.target_run_id &&
        message.additional_kwargs?.run_input_id === item.id,
    )
  );
}

// POST establishes identity and order even if its list refresh is still in
// flight at EOF. GET can confirm or cancel it. Neither source guarantees
// that all earlier inputs survive compaction or the Gateway's list limit.
function steerBoundary(
  runId: string | null | undefined,
  live: AgentThreadState | undefined,
  posted: RunInput[] = [],
  prior: RunInput[] = [],
  current: RunInput[] = [],
): { inputs: SteerReceipt[]; pending: boolean } {
  if (!runId) return { inputs: [], pending: false };
  const receipts = new Map<string, RunInput>();
  for (const item of [...posted, ...prior, ...current]) {
    if (item.target_run_id !== runId || item.mode !== "steer") continue;
    const old = receipts.get(item.id);
    if (!old || old.status === "pending" || old.status === "applying")
      receipts.set(item.id, item);
  }
  // Prefer the ordering actually observed in a single response (including
  // equal timestamps). A disjoint older window must not roll it back.
  const windows = [current, prior, posted];
  function newer(a: RunInput, b: RunInput) {
    for (const items of windows) {
      const left = items.findIndex((x) => x.id === a.id);
      const right = items.findIndex((x) => x.id === b.id);
      if (left >= 0 && right >= 0) return left > right;
    }
    return (
      (runStartMicros(a.created_at) ?? 0) >= (runStartMicros(b.created_at) ?? 0)
    );
  }
  let listed: RunInput | undefined;
  for (const items of windows) {
    for (let i = items.length - 1; i >= 0; i--) {
      const item = receipts.get(items[i]!.id);
      if (!item || item.status === "not_applied" || item.status === "cancelled")
        continue;
      if (!listed || newer(item, listed)) listed = item;
      break;
    }
  }
  const progress = live?.applied_run_inputs;
  let latest: SteerReceipt | undefined = listed;
  // A compacted stream can prove it has already crossed the listed
  // input without retaining its human message.
  const crossed =
    !listed || (progress?.run_id === runId && progress.ids.includes(listed.id));
  let reached = !listed;
  for (const message of live?.messages ?? []) {
    const id = message.additional_kwargs?.run_input_id;
    if (
      message.type !== "human" ||
      taskRunId(message) !== runId ||
      !isNonEmptyString(id)
    )
      continue;
    if (id === listed?.id) reached = true;
    // Progress is a set, not a position in messages. Only unseen inputs
    // can extend a compacted prefix without an explicit ordering.
    if (reached || (crossed && !receipts.has(id)))
      latest = {
        id,
        target_run_id: runId,
        message_id: message.id,
        created_at: receipts.get(id)?.created_at,
      };
  }
  const pending =
    !!listed &&
    listed.status !== "applied" &&
    !hasAppliedInput(listed, live?.applied_run_inputs, live?.messages ?? []);
  if (latest) return { inputs: [latest], pending };
  // Graph IDs are a set. Without messages or receipts we know no order.
  return {
    inputs:
      progress?.run_id === runId
        ? progress.ids.map((id) => ({ id, target_run_id: runId }))
        : [],
    pending: false,
  };
}

// Input receipts are chronological. A summary may remove any earlier
// steering messages, or the entire prompt. Only a retained prefix that
// still precedes the last applied input makes the answer stale.
function precedesSteer(
  values: AgentThreadState,
  last: SteerReceipt,
  messageId?: string,
) {
  const messages = values.messages ?? [];
  // An applied ID may survive while visible messages still end at an
  // older input. The message sequence determines which answer we can quote.
  if (hasAppliedInput(last, undefined, messages)) return false;
  // The Gateway records cumulative delivered IDs for one run. Missing
  // membership proves a rollback, membership alone cannot date an answer.
  const progress = values.applied_run_inputs;
  if (
    progress?.run_id === last.target_run_id &&
    !progress.ids.includes(last.id)
  )
    return true;
  // Approval resumes have no new prompt. A fully compacted, precisely
  // attributed response must still reach continuationHead for validation.
  let prefix = !messageId;
  let beforeHuman = true;
  for (const message of messages) {
    if (message.type !== "human") {
      if (
        beforeHuman &&
        message.type === "ai" &&
        getMessageRunId(message) === last.target_run_id
      )
        prefix = false;
      continue;
    }
    if (isRestoredInput(message)) continue;
    beforeHuman = false;
    if (last.message_id && matchesSubmission(message, last.message_id))
      return false;
    if (
      (messageId && matchesSubmission(message, messageId)) ||
      (taskRunId(message) === last.target_run_id &&
        message.additional_kwargs?.run_input_id)
    )
      prefix = true;
  }
  // With no prompt the selection below still requires exact run ownership.
  return prefix;
}

// An SDK reader can see the full checkpoint before the projected history.
// Retain the last reply of an idle checkpoint on this receipt only.
// The next history read can already describe a different run.
type RecoveryProof = {
  checkpoint: string;
  terminal?: { reply: AIMessage; time: number; values: AgentThreadState };
  replies: Set<string>;
  inputs: Set<string>;
};

function recoveryProof(
  data: unknown,
  runId: string,
): RecoveryProof | undefined {
  const checkpoint = recoveryCheckpoint(data);
  if (!checkpoint) return;
  const state = data as AgentThreadState;
  const progress = state.applied_run_inputs;
  const inputs = new Set<string>(
    progress?.run_id === runId ? progress.ids : [],
  );
  const replies = new Set<string>();
  for (const message of state.messages ?? []) {
    if (message.type === "ai" && message.id) {
      const owner = getMessageRunId(message);
      if (!owner || owner === runId) replies.add(message.id);
    }
    if (
      message.type === "human" &&
      !isRestoredInput(message) &&
      taskRunId(message) === runId
    ) {
      const id = message.additional_kwargs?.run_input_id;
      if (isNonEmptyString(id)) inputs.add(id);
    }
  }
  if (!inputs.size || !replies.size) return;
  const reply = state.messages
    .filter((message) => !isRestoredInput(message))
    .at(-1);
  const time = runStartMicros(checkpoint.createdAt);
  const terminal =
    checkpoint.idle &&
    time !== null &&
    reply?.type === "ai" &&
    reply.id &&
    replies.has(reply.id) &&
    !hasToolCalls(reply) &&
    !isHiddenFromUIMessage(reply) &&
    extractContentFromMessage(reply)
      ? { reply, time, values: { ...state, messages: [reply] } }
      : undefined;
  return { checkpoint: checkpoint.id, replies, inputs, terminal };
}

function historyCheckpoint(state: ThreadState<AgentThreadState> | undefined) {
  if (!state) return;
  const id: unknown =
    Reflect.get(state, "checkpoint_id") ?? state.checkpoint?.checkpoint_id;
  return {
    idle: state.next?.length === 0 && !state.tasks?.length,
    id: isNonEmptyString(id) ? id : undefined,
    time: runStartMicros(state.created_at ?? undefined),
  };
}

function confirmsReply(
  proof: RecoveryProof | undefined,
  checkpoint: unknown,
  reply: string | undefined,
  inputs: SteerReceipt[],
) {
  return !!(
    proof &&
    proof.checkpoint === checkpoint &&
    reply &&
    proof.replies.has(reply) &&
    inputs.length &&
    inputs.every((input) => proof.inputs.has(input.id))
  );
}

// Another tab can supply a steer outside the input list. Without its
// timestamp, correlate the two Gateway projections by exact checkpoint ID.
// A read racing a different checkpoint shares the original retry budget.
async function confirmCheckpointInputs(
  threadId: string,
  checkpointId: string,
  replyId: string | undefined,
  inputs: SteerReceipt[],
  signal: AbortSignal,
) {
  const runId = inputs[0]?.target_run_id;
  if (!replyId || !runId) return false;
  try {
    const values = await readRecoveryState(getAPIClient(), threadId, signal);
    return confirmsReply(
      recoveryProof(values, runId),
      checkpointId,
      replyId,
      inputs,
    );
  } catch {
    return false;
  }
}

// A delta may arrive before its feed position was stamped. As in the
// visible history, a republished message keeps its earliest position.
function replyPosition(
  client: QueryClient,
  threadId: string,
  runId?: string | null,
) {
  return (message: Message) => {
    let seq = trustedMessageSeq(message);
    if (!message.id || !runId) return seq;
    const feed = client.getQueryData<InfiniteData<ThreadMessagesPageResponse>>(
      threadHistoryQueryKey(threadId),
    );
    for (const page of feed?.pages ?? []) {
      for (const row of page.data) {
        if (
          row.run_id === runId &&
          row.content.id === message.id &&
          isValidMessageSeq(row.seq) &&
          (seq === undefined || row.seq < seq)
        )
          seq = row.seq;
      }
    }
    return seq;
  };
}

// Input receipts identify a turn, not a particular reply. One steer can
// produce several assistant bubbles. Shared IDs or feed positions order them.
// When compaction removes all anchors, retain the observation until we can
// consult a terminal checkpoint, including its metadata, outside the reader.
function compareRunReplies(
  runId: string | null | undefined,
  known: AgentThreadState | undefined,
  candidate: AgentThreadState | undefined,
  inputs: SteerReceipt[],
  position: ReturnType<typeof replyPosition>,
  reply = known?.messages?.at(-1),
  next = candidate?.messages?.at(-1),
) {
  if (
    !runId ||
    !known ||
    !candidate ||
    reply?.type !== "ai" ||
    next?.type !== "ai" ||
    !reply.id ||
    !next.id ||
    reply.id === next.id ||
    hasToolCalls(reply) ||
    !extractContentFromMessage(reply)
  )
    return;
  if (candidate.messages?.some((m) => m.id === reply.id)) return;
  if (known.messages?.some((m) => m.id === next.id)) return "older";
  if (getMessageRunId(next) === runId && getMessageRunId(reply) === runId) {
    const a = position(reply),
      b = position(next);
    if (a !== undefined && b !== undefined && a !== b)
      return a < b ? "newer" : "older";
  }
  if (
    !inputs.length ||
    !inputs.every((input) =>
      hasAppliedInput(input, known.applied_run_inputs, known.messages),
    )
  )
    return;
  // A newly applied input can still advance the same reader.
  const before = known.applied_run_inputs,
    after = candidate.applied_run_inputs;
  if (
    before?.run_id === runId &&
    after?.run_id === runId &&
    before.ids.every((id) => after.ids.includes(id)) &&
    after.ids.some((id) => !before.ids.includes(id))
  )
    return;
  if (getMessageRunId(next) !== runId) return "older";
  // /history serializes a projection, unlike /state. Only a progress
  // record for this run can contradict an applied input. Missing progress
  // leaves a disjoint reply for the terminal checkpoint check.
  if (
    after?.run_id === runId &&
    !inputs.every((input) =>
      hasAppliedInput(input, after, candidate.messages ?? []),
    )
  )
    return "older";
  return "unresolved";
}

// A single admitted run can attach multiple SDK readers. Compare both
// snapshots against the same input boundary. A compacted reply can advance
// past an earlier input even though it no longer contains that message.
function advanceReader(
  position: ReturnType<typeof replyPosition>,
  runId: string,
  prior: AgentThreadState | undefined,
  incoming: AgentThreadState,
  messageId?: string,
  posted?: RunInput[],
  receipts?: RunInput[],
) {
  if (!prior) return incoming;
  const { inputs } = steerBoundary(runId, prior, posted, receipts);
  const progress = incoming.applied_run_inputs;
  const order = compareRunReplies(runId, prior, incoming, inputs, position);
  if (order === "older" || order === "unresolved") return prior;
  for (const input of inputs) {
    if (!precedesSteer(incoming, input, messageId)) continue;
    if (precedesSteer(prior, input, messageId)) continue;
    // Another tab's later input can be absent from the receipt window.
    // Only a new applied ID can move beyond an already observed input.
    const seen = prior.applied_run_inputs;
    if (
      progress?.run_id === runId &&
      seen?.run_id === runId &&
      progress.ids.includes(input.id)
    ) {
      const added = new Set(
        progress.ids.filter((id) => !seen.ids.includes(id)),
      );
      if (
        incoming.messages.some((message) => {
          const id = message.additional_kwargs?.run_input_id;
          return (
            message.type === "human" &&
            taskRunId(message) === runId &&
            isNonEmptyString(id) &&
            added.has(id)
          );
        })
      )
        continue;
    }
    return prior;
  }
  const before = incoming.messages.at(-1)?.id;
  if (
    before &&
    prior.messages.at(-1)?.id !== before &&
    prior.messages.some((m) => m.id === before)
  )
    return prior;
  return incoming;
}

// Normalize Gateway context before looking for a turn. Dynamic context
// borrows the original ID for a system reminder and moves the actual human
// to {id}__user. Conversation references add a hidden hint to that human.
// Keep hidden submissions (including Save) as real turn boundaries.
function completionMessages(
  values: AgentThreadState,
  runId: string | null | undefined,
) {
  const result: Message[] = [];
  let awaitingReply = false;
  for (const message of values.messages ?? []) {
    if (
      message.type === "system" ||
      message.additional_kwargs?.dynamic_context_reminder === true
    )
      continue;
    if (message.type === "human") {
      if (
        runId &&
        isNonEmptyString(message.additional_kwargs?.run_input_id) &&
        taskRunId(message) === runId
      ) {
        awaitingReply = true;
        continue;
      }
      const previous = result.at(-1);
      if (
        previous?.type === "human" &&
        !isHiddenFromUIMessage(previous) &&
        isHiddenFromUIMessage(message) &&
        (!taskRunId(message) || taskRunId(message) === runId)
      )
        continue;
      if (awaitingReply) return [];
    } else if (message.type === "ai" || message.type === "tool") {
      awaitingReply = false;
    }
    result.push(message);
  }
  // An input at the end must not promote an earlier progress update.
  return awaitingReply ? [] : result;
}

// A checkpoint may include older turns and a successor. Tool names and
// call IDs can repeat across them, so only expose this submission's turn.
function submissionHead(
  values: AgentThreadState | undefined,
  id: string,
  runId: string | null | undefined,
) {
  if (!values) return undefined;
  const messages = completionMessages(values, runId);
  const start = messages.findIndex(
    (message) => message.type === "human" && matchesSubmission(message, id),
  );
  if (start < 0) {
    // Compaction may have removed the prompt. Only keep responses with
    // explicit ownership, never an unlabelled tail or the next turn.
    if (!runId) return undefined;
    const owned: Message[] = [];
    for (const message of messages) {
      if (message.type === "human") break;
      if (
        (message.type === "ai" || message.type === "tool") &&
        getMessageRunId(message) === runId
      )
        owned.push(message);
    }
    return owned.length ? { ...values, messages: owned } : undefined;
  }
  // The SDK can echo the locally submitted human in a messages frame.
  // Only a different submission starts the next turn.
  const turn = messages
    .slice(start)
    .filter(
      (message, index) =>
        index === 0 ||
        message.type !== "human" ||
        !matchesSubmission(message, id),
    );
  const next = turn.findIndex(
    (message, index) => index > 0 && message.type === "human",
  );
  return { ...values, messages: next < 0 ? turn : turn.slice(0, next) };
}

// A resume appends to a turn instead of submitting a new human message.
// A delayed checkpoint can still end at the pause, or include the next POST.
type Continuation = {
  seen: Set<string>;
  humanId?: string;
  approvalTools?: Set<string>;
  paused?: boolean;
  pendingTools?: Set<string>;
  onHandoff?: () => void;
};

// Two mounted consumers can resume the same turn. The accepted request,
// unlike the checkpoint's inherited run IDs, identifies the handoff. Only
// pending readers listen, and no thread history or responses are retained.
function approvalChannel(account: string | null | undefined, thread: string) {
  return (
    "deerflow:approval:" + JSON.stringify([typeof account, account, thread])
  );
}

function openApprovalChannel(name: string) {
  try {
    return new window.BroadcastChannel(name);
  } catch {
    // A restricted browser can still deliver same-document admissions.
    return undefined;
  }
}

function isApprovalResult(message: Message, boundary: Continuation) {
  return (
    message.type === "tool" &&
    !!boundary.approvalTools?.has(message.tool_call_id) &&
    !(message.id && boundary.seen.has(message.id))
  );
}

function continuationHead(
  values: AgentThreadState | undefined,
  boundary: Continuation,
  runId: string | null | undefined,
  beforeId?: string,
  allowAnsweredPause = false,
) {
  if (!values) return undefined;
  const messages = completionMessages(values, runId);
  const end = beforeId
    ? messages.findIndex((m) => matchesSubmission(m, beforeId))
    : -1;
  const turn = end < 0 ? messages : messages.slice(0, end);
  const { humanId, approvalTools, seen } = boundary;

  // Locate the turn first. Run attribution can be partial: a tool call
  // may have the exact run ID while the final answer inherits the human's.
  const approved = (m: Message) => isApprovalResult(m, boundary);
  // The same provider call ID can occur in several earlier turns. Resolve
  // from the newest evidence before the known successor, preferring the
  // admitted run over tool results and the previously visible human.
  let exact = -1;
  let tool = -1;
  let human = -1;
  for (const [i, message] of turn.entries()) {
    if (runId && message.type === "ai" && getMessageRunId(message) === runId)
      exact = i;
    if (approved(message)) tool = i;
    if (humanId && matchesSubmission(message, humanId)) human = i;
  }
  // A known turn with its own tool result outranks later occurrences
  // of that provider ID. A human alone can be stale at metadata arrival.
  let anchored = false;
  for (let i = human + 1; human >= 0 && i < turn.length; i++) {
    const message = turn[i]!;
    if (message.type === "human") break;
    if (approved(message)) anchored = true;
  }
  const anchor = exact >= 0 ? exact : anchored ? human : Math.max(tool, human);
  let start = anchor;
  while (start >= 0 && turn[start]?.type !== "human") start--;
  // Even a compacted prefix without a human must stop at the next human.
  const tail = turn.slice(start + 1);
  const stop = anchor >= 0 ? tail.findIndex((m) => m.type === "human") : -1;
  let result = stop < 0 ? tail : tail.slice(0, stop);
  const proof = result.find(approved);
  const inherited =
    start >= 0
      ? turn[start]?.additional_kwargs?.run_id
      : proof && getMessageRunId(proof);
  // Another approval can resume the same human turn in another session.
  // Its own AI marker ends this run, whereas a parent marker is a fallback.
  if (exact >= 0) {
    const successor = result.findIndex((m, i) => {
      if (i + start + 1 <= exact || m.type !== "ai") return false;
      const marker = getMessageRunId(m);
      return !!marker && marker !== runId && marker !== inherited;
    });
    if (successor >= 0) {
      let end = successor;
      while (end > 0 && result[end - 1]?.type !== "ai") end--;
      result = result.slice(0, end);
    }
  }
  // waiting_for_input identifies a request, not the last indexed AI.
  // A lookup with a result can precede the actual request in this run.
  if (boundary.paused && approvalTools) {
    // An outstanding request at the head is the pause. If another
    // consumer already answered it, ignore that consumer's lookups.
    const tail = result.at(-1);
    const next = boundary.pendingTools;
    const first =
      exact >= 0 ? exact - start - 1 : result.findIndex(approved) + 1;
    const requests = result.flatMap((message, index) => {
      if (index < first || message.type !== "ai") return [];
      const calls = getToolCalls(message);
      if (next && !calls.some((call) => call.id && next.has(call.id)))
        return [];
      return calls.length ? [index] : [];
    });
    // One possible request is unambiguous. Several completed calls can
    // straddle the pause. Give the accepted handoff a chance to identify it.
    if (
      !next &&
      requests.length > 1 &&
      !allowAnsweredPause &&
      !(tail?.type === "ai" && getToolCalls(tail).length)
    )
      return undefined;
    const request =
      !next && tail?.type === "ai" && getToolCalls(tail).length
        ? result.length - 1
        : (requests[0] ?? -1);
    if (request < 0 || (exact < 0 && !result.slice(0, request).some(approved)))
      return undefined;
    result = result.slice(0, request + 1);
  }
  const last = result.at(-1);
  if (!last || last.type === "human" || (last.id && seen.has(last.id)))
    return undefined;
  if (humanId && anchor < 0 && result.some((m) => m.type === "human"))
    return undefined;

  const marker = getMessageRunId(last);
  if (marker && marker !== runId && marker !== inherited) return undefined;
  // Provider call IDs can recur on the next approval. Reject the original
  // request only when neither its result nor the new run identifies the reply.
  if (
    approvalTools &&
    exact < 0 &&
    !proof &&
    getToolCalls(last).some((call) => call.id && approvalTools.has(call.id))
  )
    return undefined;
  return { ...values, messages: result };
}

function runInputMessages(run: AppRun): unknown[] {
  const kwargs: unknown = Reflect.get(run, "kwargs");
  const input: unknown =
    kwargs && typeof kwargs === "object"
      ? Reflect.get(kwargs, "input")
      : undefined;
  const messages: unknown =
    input && typeof input === "object"
      ? Reflect.get(input, "messages")
      : undefined;
  return Array.isArray(messages) ? messages : [];
}

function includesSubmission(run: AppRun, id: string) {
  return runInputMessages(run).some((message) =>
    matchesSubmission(message, id),
  );
}

function joinedMessageId(run: AppRun | undefined) {
  if (!run) return undefined;
  return lastHumanId(runInputMessages(run));
}

function lastHumanId(messages: readonly unknown[]) {
  for (let i = messages.length - 1; i >= 0; i--) {
    const item = messages[i];
    if (
      item &&
      typeof item === "object" &&
      "type" in item &&
      item.type === "human"
    )
      return "id" in item && typeof item.id === "string" ? item.id : undefined;
  }
  return undefined;
}

type ActiveRunRejoinState = {
  attempts: number;
  inFlight: boolean;
  retryTimer: ReturnType<typeof setTimeout> | null;
  runId: string | null;
  settled: boolean;
  threadId: string | null;
};

function createActiveRunRejoinState(
  threadId: string | null = null,
  runId: string | null = null,
): ActiveRunRejoinState {
  return {
    attempts: 0,
    inFlight: false,
    retryTimer: null,
    runId,
    settled: false,
    threadId,
  };
}

function readReconnectRun(threadId: string): string | null {
  try {
    return window.sessionStorage.getItem(`lg:stream:${threadId}`);
  } catch {
    return null;
  }
}

function rememberReconnectRun(threadId: string, runId: string): void {
  try {
    window.sessionStorage.setItem(`lg:stream:${threadId}`, runId);
  } catch {
    // The stream can still be joined, but SDK stop cannot cancel it without
    // the tab-local run pointer.
  }
}

/**
 * Prefix of the client-generated id minted once per turn for the visible
 * human message (`${LOCAL_HUMAN_MESSAGE_ID_PREFIX}${uuid()}`); the optimistic
 * display copy and the submitted message share it, and the server echo
 * (`<id>__user`) keeps it. Consumers that must recognize an optimistic human
 * (e.g. the send-scroll pin) match on this prefix instead of restating it.
 */
export const LOCAL_HUMAN_MESSAGE_ID_PREFIX = "local-human-";
/**
 * The turn this client submitted, recorded at dispatch time. The visible human
 * input gets one client-generated identity shared by the optimistic display
 * copy and the submitted message, so the turn anchor is a *known* identity
 * instead of a guess derived from the pre-submit baseline. `humanIdentity` is
 * the normalized identity (`message:<id>`) of that human, or null when the
 * turn has no visible human (hidden human-input reply, regenerate replay) —
 * such turns must never borrow an older visible human as their anchor.
 */
export type LocalTurnAnchor = {
  threadId: string;
  humanIdentity: string | null;
  baselineIdentities: ReadonlySet<string>;
  /** Canonical REST-history identities already loaded when this turn began. */
  preSubmitHistoryIdentities: ReadonlySet<string>;
  /** Transient-bridge identities already established before this turn began. */
  preSubmitBridgeIdentities: ReadonlySet<string>;
  /**
   * Highest authoritative feed position known before submit. Older pages that
   * arrive later may still be confirmed as pre-submit history through this
   * boundary; messages from later external turns may not.
   */
  preSubmitMaxSeq?: number;
};

function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.length > 0;
}

const EMPTY_THREAD_VALUES: AgentThreadState = {
  title: "",
  messages: [],
  artifacts: [],
  todos: [],
};

const SUMMARIZATION_MIDDLEWARE_UPDATE_KEYS = new Set([
  "SummarizationMiddleware.before_model",
  "DeerFlowSummarizationMiddleware.before_model",
]);

function maxMessageSeq(messages: Message[]): number | undefined {
  let maxSeq: number | undefined;
  for (const message of messages) {
    const seq = trustedMessageSeq(message);
    if (seq !== undefined && (maxSeq === undefined || seq > maxSeq)) {
      maxSeq = seq;
    }
  }
  return maxSeq;
}

function getConfirmedPreSubmitHistoryIdentities(
  visibleHistory: Message[],
  localTurnAnchor: LocalTurnAnchor | null,
): Set<string> {
  if (localTurnAnchor === null) {
    return new Set();
  }
  const confirmed = new Set([
    ...localTurnAnchor.preSubmitHistoryIdentities,
    ...localTurnAnchor.preSubmitBridgeIdentities,
  ]);
  const maxSeq = localTurnAnchor.preSubmitMaxSeq;
  if (maxSeq === undefined) {
    return confirmed;
  }
  for (const message of visibleHistory) {
    const identity = messageIdentity(message);
    const seq = trustedMessageSeq(message);
    if (identity !== undefined && seq !== undefined && seq <= maxSeq) {
      confirmed.add(identity);
    }
  }
  return confirmed;
}

function findMessageRunIdByIdentity(
  messages: Message[],
  identity: string,
): string | undefined {
  for (const message of messages) {
    if (messageIdentity(message) !== identity) {
      continue;
    }
    const runId = getMessageRunId(message);
    if (runId) {
      return runId;
    }
  }
  return undefined;
}

function isStaleTaskRow(previous: RunMessage | undefined, next: RunMessage) {
  return (
    previous !== undefined &&
    isStaleTaskPlaceholder(
      previous.content,
      next.content,
      previous.run_id,
      next.run_id,
    )
  );
}

function dedupeRunMessagesByIdentity(messages: RunMessage[]): RunMessage[] {
  const lastIndexByIdentity = new Map<string, number>();
  messages.forEach((message, index) => {
    const identity = messageIdentity(message.content);
    if (identity) {
      const key = `${message.run_id}:${identity}`;
      const previous = lastIndexByIdentity.get(key);
      if (
        previous === undefined ||
        !isStaleTaskRow(messages[previous], message)
      ) {
        lastIndexByIdentity.set(key, index);
      }
    }
  });

  return messages.filter((message, index) => {
    const identity = messageIdentity(message.content);
    if (!identity) {
      return true;
    }
    return lastIndexByIdentity.get(`${message.run_id}:${identity}`) === index;
  });
}

export function removeSetItems<T>(
  values: ReadonlySet<T>,
  itemsToRemove: Iterable<T>,
) {
  const next = new Set(values);
  for (const item of itemsToRemove) {
    next.delete(item);
  }
  return next;
}

export function buildVisibleHistoryMessages(
  messageRows: RunMessage[],
  supersededRunIds: ReadonlySet<string>,
) {
  const visibleRows = messageRows.filter(
    (message) => !supersededRunIds.has(message.run_id),
  );
  // Content and position converge separately for a repeated identity: the
  // newest visible row supplies the content, but the position stays the
  // earliest trusted feed row — mirroring the backend `get_message_seqs`
  // earliest-seq-wins rule, so a re-persisted update cannot push the message
  // towards the tail. Hidden control copies never contribute a visible
  // position (they only serve as a fallback when no visible row carries the
  // identity).
  const earliestSeqByIdentity = new Map<string, number>();
  const earliestVisibleSeqByIdentity = new Map<string, number>();
  for (const row of visibleRows) {
    const identity = messageIdentity(row.content);
    if (!identity || !isValidMessageSeq(row.seq)) {
      continue;
    }
    const known = earliestSeqByIdentity.get(identity);
    if (known === undefined || row.seq < known) {
      earliestSeqByIdentity.set(identity, row.seq);
    }
    if (!isHiddenFromUIMessage(row.content)) {
      const knownVisible = earliestVisibleSeqByIdentity.get(identity);
      if (knownVisible === undefined || row.seq < knownVisible) {
        earliestVisibleSeqByIdentity.set(identity, row.seq);
      }
    }
  }
  const deduped = dedupeMessagesByIdentity([
    // Carry the owning run_id onto the content message so historical subtask
    // cards can fetch their persisted step history on expand (#3779). run_id
    // lives on the RunMessage wrapper and would otherwise be dropped here.
    // seq rides along for the same reason: it is the thread-global position
    // this feed is ordered by, and merging needs it on the message itself to
    // place a checkpoint copy that falls outside the loaded window (#4666).
    ...visibleRows.map((message) => ({
      ...message.content,
      run_id: message.run_id,
      additional_kwargs: {
        ...message.content.additional_kwargs,
        [MESSAGE_SEQ_KEY]: message.seq,
      },
    })),
  ]);
  return deduped.map((message) => {
    const identity = messageIdentity(message);
    if (!identity) {
      return message;
    }
    const earliestSeq =
      earliestVisibleSeqByIdentity.get(identity) ??
      earliestSeqByIdentity.get(identity);
    if (
      earliestSeq === undefined ||
      message.additional_kwargs?.[MESSAGE_SEQ_KEY] === earliestSeq
    ) {
      return message;
    }
    return {
      ...message,
      additional_kwargs: {
        ...message.additional_kwargs,
        [MESSAGE_SEQ_KEY]: earliestSeq,
      },
    } as Message;
  });
}

export type ThreadMessagesPageResponse = {
  data: RunMessage[];
  has_more: boolean;
  next_before_seq: number | null;
};

/**
 * Validate the sequence fields that history reconciliation and pagination use
 * as runtime identities. The static RunMessage type cannot protect this JSON
 * boundary from version skew or malformed responses.
 */
export function parseThreadMessagesPageResponse(
  value: unknown,
): ThreadMessagesPageResponse {
  if (typeof value !== "object" || value === null) {
    throw new Error("Thread history returned an invalid response.");
  }

  const data = Reflect.get(value, "data");
  const hasMore = Reflect.get(value, "has_more");
  const nextBeforeSeq = Reflect.get(value, "next_before_seq");
  if (!Array.isArray(data) || typeof hasMore !== "boolean") {
    throw new Error("Thread history returned an invalid response.");
  }

  const seenSeqs = new Set<number>();
  for (const row of data) {
    const seq =
      typeof row === "object" && row !== null
        ? Reflect.get(row, "seq")
        : undefined;
    if (!isValidMessageSeq(seq)) {
      throw new Error("Thread history returned a row with an invalid seq.");
    }
    if (seenSeqs.has(seq)) {
      throw new Error("Thread history returned duplicate seq values.");
    }
    seenSeqs.add(seq);
  }

  if (
    (hasMore && !isValidMessageSeq(nextBeforeSeq)) ||
    (!hasMore && nextBeforeSeq !== null)
  ) {
    throw new Error(
      "Thread history returned an invalid next_before_seq cursor.",
    );
  }

  return value as ThreadMessagesPageResponse;
}

export function getThreadHistoryNextPageParam(
  lastPage: ThreadMessagesPageResponse,
): number | undefined {
  if (!lastPage.has_more) {
    return undefined;
  }
  if (lastPage.next_before_seq === null) {
    console.warn(
      "Thread history returned has_more without next_before_seq; pagination cannot continue.",
    );
    return undefined;
  }
  return lastPage.next_before_seq;
}

export const threadHistoryQueryKey = (threadId: string) =>
  ["thread-messages", threadId] as const;

export function buildThreadMessagesPageUrl(
  baseUrl: string,
  threadId: string,
  beforeSeq?: number,
  limit?: number,
) {
  const normalizedBaseUrl = baseUrl.replace(/\/$/, "");
  const path = `/api/threads/${encodeURIComponent(threadId)}/messages/page`;
  const url = new URL(
    `${normalizedBaseUrl}${path}`,
    typeof window !== "undefined" ? window.location.origin : "http://localhost",
  );
  if (beforeSeq !== undefined) {
    url.searchParams.set("before_seq", String(beforeSeq));
  }
  if (limit !== undefined) url.searchParams.set("limit", String(limit));
  return normalizedBaseUrl ? url.toString() : `${url.pathname}${url.search}`;
}

export function flattenThreadHistoryPages(
  pages: ThreadMessagesPageResponse[],
): RunMessage[] {
  // Reconciliation and export need both copies to pair the latest content
  // with its earliest seq, e.g. a task result arriving after Steer.
  return pages
    .slice()
    .reverse()
    .flatMap((page) => page.data);
}

/** Read persisted history independently of the loaded UI and compacted state. */
export async function fetchThreadExportMessages(threadId: string) {
  const pages: ThreadMessagesPageResponse[] = [];
  let beforeSeq: number | undefined;
  do {
    const response = await fetch(
      buildThreadMessagesPageUrl(getBackendBaseURL(), threadId, beforeSeq, 200),
    );
    if (!response.ok) {
      throw new Error("Failed to load conversation for export.");
    }
    const page = parseThreadMessagesPageResponse(await response.json());
    const next = getThreadHistoryNextPageParam(page);
    if (
      next !== undefined &&
      (page.data.length === 0 ||
        next !== page.data[0]?.seq ||
        (beforeSeq !== undefined && next >= beforeSeq))
    ) {
      throw new Error("Thread export history cursor did not advance.");
    }
    pages.push(page);
    beforeSeq = next;
  } while (beforeSeq !== undefined);
  return mergeMessages(
    buildVisibleHistoryMessages(
      flattenThreadHistoryPages(pages),
      new Set<string>(),
    ),
    [],
    [],
  );
}

/**
 * Preserve rows that this client has already loaded while newest-first cursor
 * pages move forward during a long run.
 *
 * A background refetch recalculates every loaded page from the refreshed first
 * page. When older pages have not all been loaded yet, that can displace rows
 * which were visible a moment ago even though they still exist on the server.
 * Thread-global seq is the authoritative order; refreshed copies win without
 * moving their established position.
 */
export function reconcileThreadHistoryRows(
  previousRows: RunMessage[],
  currentRows: RunMessage[],
  isAuthoritativeComplete: boolean,
): RunMessage[] {
  const sourceRows = isAuthoritativeComplete
    ? currentRows
    : [...previousRows, ...currentRows];
  if (sourceRows.some((row) => !isValidMessageSeq(row.seq))) {
    console.error(
      "Thread history reconciliation received an invalid sequence value.",
    );
    // Never skip an invalid row or feed it into Map/Array.sort: either choice
    // can silently lose or misorder messages. A failed refresh keeps the last
    // known-good snapshot; an invalid first snapshot degrades to server order.
    return previousRows.length > 0 ? previousRows : currentRows;
  }

  const rowsBySeq = new Map<number, RunMessage>();
  for (const row of sourceRows) {
    // A retained result may already be anchored at its placeholder's seq.
    if (!isStaleTaskRow(rowsBySeq.get(row.seq), row)) {
      rowsBySeq.set(row.seq, row);
    }
  }

  const sortedRows = [...rowsBySeq.values()].sort(
    (left, right) => left.seq - right.seq,
  );
  const reconciled = dedupeRunMessagesByIdentity(sortedRows);
  // Deduping collapses a re-persisted identity to its newest copy, but per
  // the backend `get_message_seqs` earliest-seq-wins rule the message keeps
  // the position it first occupied (see buildVisibleHistoryMessages).
  // Re-anchor the surviving row to the earliest seq the identity held in
  // this window, otherwise a re-persisted update pushes the message towards
  // the tail. Prefer visible rows so a hidden control copy cannot move its
  // visible twin; hidden rows provide a fallback only when no visible copy exists.
  const earliestSeqByRunIdentity = new Map<string, number>();
  const earliestVisibleSeqByRunIdentity = new Map<string, number>();
  for (const row of sortedRows) {
    const identity = messageIdentity(row.content);
    if (!identity || !isValidMessageSeq(row.seq)) {
      continue;
    }
    const key = `${row.run_id}:${identity}`;
    const known = earliestSeqByRunIdentity.get(key);
    if (known === undefined || row.seq < known) {
      earliestSeqByRunIdentity.set(key, row.seq);
    }
    if (!isHiddenFromUIMessage(row.content)) {
      const knownVisible = earliestVisibleSeqByRunIdentity.get(key);
      if (knownVisible === undefined || row.seq < knownVisible) {
        earliestVisibleSeqByRunIdentity.set(key, row.seq);
      }
    }
  }
  const anchored = reconciled.map((row) => {
    const identity = messageIdentity(row.content);
    if (!identity) {
      return row;
    }
    const key = `${row.run_id}:${identity}`;
    const earliestSeq =
      earliestVisibleSeqByRunIdentity.get(key) ??
      earliestSeqByRunIdentity.get(key);
    if (earliestSeq === undefined || row.seq === earliestSeq) {
      return row;
    }
    return { ...row, seq: earliestSeq };
  });
  // Re-anchoring can change row order. Sort before comparing with the retained
  // snapshot so unchanged reconciliations can still reuse the previous array.
  anchored.sort((left, right) => left.seq - right.seq);
  if (
    anchored.length === previousRows.length &&
    anchored.every((row, index) => {
      const previous = previousRows[index];
      if (!previous) {
        return false;
      }
      // Re-anchoring rebuilds the row object on every pass; treat a row whose
      // run_id, seq and content reference all match as unchanged so the
      // retained-history state can stay referentially stable.
      return (
        row === previous ||
        (row.run_id === previous.run_id &&
          row.seq === previous.seq &&
          row.content === previous.content)
      );
    })
  ) {
    return previousRows;
  }
  return anchored;
}

// mergeMessages now lives in ./message-order (pure, unit-testable ordering
// module); it is imported above and re-exported here so existing consumers of
// this module keep working unchanged.
export { mergeMessages };

/**
 * Collect live run ids that were not part of the pre-submit checkpoint.
 * An empty result is safe because restoreLocalTurnMessageOrder independently
 * anchors the current turn from the pending human's run_id when interrupt/stop
 * has already flushed the live steps into canonical history.
 */
export function getCurrentTurnRunIds(
  messages: Message[],
  baselineMessageIdentities: ReadonlySet<string> | null,
  confirmedHistoryIdentities: ReadonlySet<string> = EMPTY_MESSAGE_IDENTITIES_SET,
): Set<string> {
  const runIds = new Set<string>();
  if (baselineMessageIdentities === null) {
    return runIds;
  }

  for (const message of messages) {
    if (
      (message.type !== "ai" && message.type !== "tool") ||
      isHiddenFromUIMessage(message)
    ) {
      continue;
    }
    const identity = messageIdentity(message);
    const runId = getMessageRunId(message);
    if (
      runId &&
      (!identity ||
        (!baselineMessageIdentities.has(identity) &&
          !confirmedHistoryIdentities.has(identity)))
    ) {
      runIds.add(runId);
    }
  }
  return runIds;
}

/**
 * Keep messages from a locally submitted turn behind that turn's user input.
 * LangGraph `messages-tuple` events can publish the first AI/tool steps before
 * canonical history contains the user message. Those steps are not part of the
 * pre-submit baseline, so move only that visible pending segment behind the
 * latest new human message. Conversely, a baseline or history-confirmed message
 * from an established turn can be woven after that human before a live
 * checkpoint tail; move those established messages back before the input. The
 * caller keeps the baseline after stream completion because the SDK may retain
 * its transient event order until the next submit.
 */
export function restoreLocalTurnMessageOrder(
  messages: Message[],
  baselineMessageIdentities: ReadonlySet<string>,
  confirmedHistoryIdentities: ReadonlySet<string> = EMPTY_MESSAGE_IDENTITIES_SET,
  currentTurnRunIds: ReadonlySet<string> = EMPTY_MESSAGE_IDENTITIES_SET,
  anchorHumanIdentity?: string | null,
  canonicalHistoryIdentities: ReadonlySet<string> = confirmedHistoryIdentities,
): Message[] {
  // When the caller recorded the exact human identity this turn submitted
  // (LocalTurnAnchor), only that message may anchor the repair. `null` means
  // the turn has no visible human at all (hidden human-input reply,
  // regenerate replay): no human may be borrowed from history. An identity
  // that has not reached the render snapshot yet means the display is a frame
  // behind — keep the established order instead of re-anchoring on an older
  // history-only human (absence from the checkpoint baseline is not proof
  // that a message belongs to this turn).
  if (anchorHumanIdentity === null) {
    return messages;
  }
  let pendingHumanIndex = -1;
  if (anchorHumanIdentity !== undefined) {
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      const message = messages[index]!;
      if (
        message.type === "human" &&
        !isHiddenFromUIMessage(message) &&
        messageIdentity(message) === anchorHumanIdentity
      ) {
        pendingHumanIndex = index;
        break;
      }
    }
  } else {
    // Compat path for callers without a local-turn anchor. Context compaction
    // can omit an older human from the checkpoint while the REST history page
    // still supplies it, so anchor on the LATEST visible human that is not in
    // the baseline; an old history-only turn then cannot claim the current
    // stream. A freshly submitted human may not have a server id yet, and
    // identity-less messages are necessarily absent from the baseline.
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      const message = messages[index]!;
      const identity = messageIdentity(message);
      if (
        message.type === "human" &&
        !isHiddenFromUIMessage(message) &&
        (identity === undefined || !baselineMessageIdentities.has(identity))
      ) {
        pendingHumanIndex = index;
        break;
      }
    }
  }
  if (pendingHumanIndex < 0) {
    return messages;
  }

  // The fixed confirmed set decides which suffix messages may move back across
  // this turn's human. The wider canonical set has a different job in the
  // prefix: a REST-history message is not speculative current-turn output just
  // because the latest-page window advanced after submit.
  const isConfirmedHistoryMessage = (identity: string | undefined) =>
    identity !== undefined && confirmedHistoryIdentities.has(identity);
  const isCanonicalHistoryMessage = (identity: string | undefined) =>
    identity !== undefined && canonicalHistoryIdentities.has(identity);
  // Steps of the CURRENT run must never be treated as displaced history: after
  // an interrupt/stop the current turn's already-executed steps are persisted
  // into canonical history, but they still belong AFTER the new human input.
  // The pending human message itself carries the current run_id, so it is the
  // most reliable anchor even when the live checkpoint no longer holds the
  // current turn's steps (stop/interrupt can flush them to history).
  const effectiveCurrentTurnRunIds = new Set(currentTurnRunIds);
  const pendingHumanRunId = getMessageRunId(messages[pendingHumanIndex]!);
  if (pendingHumanRunId) {
    effectiveCurrentTurnRunIds.add(pendingHumanRunId);
  }
  const isCurrentTurnStep = (message: Message) => {
    const runId = getMessageRunId(message);
    return runId !== undefined && effectiveCurrentTurnRunIds.has(runId);
  };

  const stablePrefix: Message[] = [];
  const earlyPendingSteps: Message[] = [];
  for (const message of messages.slice(0, pendingHumanIndex)) {
    const identity = messageIdentity(message);
    const isVisiblePendingStep =
      (message.type === "ai" || message.type === "tool") &&
      !isHiddenFromUIMessage(message) &&
      identity !== undefined &&
      !baselineMessageIdentities.has(identity) &&
      ((!isCanonicalHistoryMessage(identity) &&
        !isConfirmedHistoryMessage(identity)) ||
        isCurrentTurnStep(message));
    if (isVisiblePendingStep) {
      earlyPendingSteps.push(message);
    } else {
      stablePrefix.push(message);
    }
  }
  const displacedMessages: Message[] = [];
  const stableSuffix: Message[] = [];
  for (const message of messages.slice(pendingHumanIndex + 1)) {
    const identity = messageIdentity(message);
    const wasPresentBeforeSubmit =
      identity !== undefined && baselineMessageIdentities.has(identity);
    const wasConfirmedInPreviousHistory =
      (message.type === "ai" || message.type === "tool") &&
      !isHiddenFromUIMessage(message) &&
      isConfirmedHistoryMessage(identity) &&
      !isCurrentTurnStep(message);
    if (wasPresentBeforeSubmit || wasConfirmedInPreviousHistory) {
      displacedMessages.push(message);
    } else {
      stableSuffix.push(message);
    }
  }
  if (earlyPendingSteps.length === 0 && displacedMessages.length === 0) {
    return messages;
  }

  return [
    ...stablePrefix,
    ...displacedMessages,
    messages[pendingHumanIndex]!,
    ...earlyPendingSteps,
    ...stableSuffix,
  ];
}

/**
 * Reconnect/reload counterpart of {@link restoreLocalTurnMessageOrder}.
 *
 * After a mid-run page reload the local-turn baseline is empty, so the local
 * restore never runs — yet the same ordering race still applies: replayed
 * `messages-tuple` steps can reach the merged list before the turn's human
 * message (the retained replay buffer may even have dropped it), and the
 * live-only human is then woven in before the next shared history anchor,
 * leaving steps of the SAME run above the user message they belong to.
 *
 * Canonical history is seq-sorted, so a visible AI/tool step sitting above
 * the last visible human while another message of the same run sits below it
 * (a "same-run sandwich") is provably misplaced. Run_id-less steps are
 * live-only (history rows always carry run_id) and are attributable to the
 * reconnected run only when a run_id-less step also follows the human.
 *
 * Only steps after the last terminal assistant answer (visible content, no
 * tool calls) in the segment are candidates: such an answer completes the
 * turn that owns it, so everything up to it belongs to a finished turn and
 * must keep its position even when run_ids are absent or uniform across
 * turns (branch-seeded history, mocked feeds). A still-streaming text step
 * can look like a terminal answer before its tool call arrives (#4304); it
 * then stays above the human until canonical history heals the order — an
 * accepted transient, far safer than pulling a completed turn's answer
 * below the next user message. A resent turn after an interrupted run and
 * pagination orphans from older turns (#4399) fail the checks as well and
 * are left untouched. When an interrupted turn and the next turn share one
 * synthetic run_id, the previous human anchor plus the missing terminal
 * answer makes step ownership ambiguous, so that layout is also preserved.
 */
export function restoreReconnectedTurnMessageOrder(
  messages: Message[],
  checkpoint = messages,
  activeRunId?: string,
): Message[] {
  let humanIndex = -1;
  for (let index = messages.length - 1; index >= 0; index--) {
    const message = messages[index];
    if (message?.type === "human" && !isHiddenFromUIMessage(message)) {
      humanIndex = index;
      break;
    }
  }
  if (humanIndex <= 0) {
    return messages;
  }

  // Steer is input within the running turn. Older snapshots may only
  // identify it by the pending task slot immediately before that input.
  // Check the original slot before history replaces it with a result.
  const human = messages[humanIndex]!;
  if (
    human.additional_kwargs?.run_input_id ||
    isUnmarkedTaskInput(
      activeRunId,
      messages[humanIndex - 2],
      messages[humanIndex - 1],
      human,
    )
  )
    return messages;
  if (
    human.id &&
    checkpoint.some(
      (m, index) =>
        m.type === "human" &&
        m.id === human.id &&
        checkpoint[index - 1]?.additional_kwargs?.subagent_pending === true,
    )
  )
    return messages;

  // Only the segment since the previous visible human can belong to the
  // active turn; older turns are anchored by their own human message.
  let segmentStart = 0;
  for (let index = humanIndex - 1; index >= 0; index--) {
    const message = messages[index];
    if (message?.type === "human" && !isHiddenFromUIMessage(message)) {
      segmentStart = index + 1;
      break;
    }
  }
  if (segmentStart >= humanIndex) {
    return messages;
  }

  // A terminal assistant answer completes the turn that owns it. Only steps
  // after the last such boundary can belong to the active turn.
  let candidateStart = segmentStart;
  for (let index = segmentStart; index < humanIndex; index++) {
    const message = messages[index]!;
    if (
      message.type === "ai" &&
      !isHiddenFromUIMessage(message) &&
      // Thinking-only blocks (Anthropic) are not completed answers: require
      // extractable text/image content to close the turn.
      extractContentFromMessage(message).length > 0 &&
      !hasToolCalls(message)
    ) {
      candidateStart = index + 1;
    }
  }

  const previousHumanRunId =
    segmentStart > 0 ? getMessageRunId(messages[segmentStart - 1]!) : undefined;
  const hasUniformRunIdSincePreviousHuman =
    previousHumanRunId !== undefined &&
    messages
      .slice(segmentStart - 1)
      .every(
        (message) =>
          isHiddenFromUIMessage(message) ||
          getMessageRunId(message) === previousHumanRunId,
      );
  if (candidateStart === segmentStart && hasUniformRunIdSincePreviousHuman) {
    return messages;
  }

  const runIdsAfter = new Set<string>();
  let hasLiveOnlyStepAfter = false;
  for (const message of messages.slice(humanIndex + 1)) {
    const runId = getMessageRunId(message);
    if (runId) {
      runIdsAfter.add(runId);
    } else if (
      (message.type === "ai" || message.type === "tool") &&
      !isHiddenFromUIMessage(message)
    ) {
      hasLiveOnlyStepAfter = true;
    }
  }

  const misplacedSteps: Message[] = [];
  const stablePrefix = messages.slice(0, candidateStart);
  for (const message of messages.slice(candidateStart, humanIndex)) {
    const isVisibleStep =
      (message.type === "ai" || message.type === "tool") &&
      !isHiddenFromUIMessage(message);
    const runId = getMessageRunId(message);
    if (
      isVisibleStep &&
      ((runId !== undefined && runIdsAfter.has(runId)) ||
        (runId === undefined && hasLiveOnlyStepAfter))
    ) {
      misplacedSteps.push(message);
    } else {
      stablePrefix.push(message);
    }
  }
  if (misplacedSteps.length === 0) {
    return messages;
  }

  return [
    ...stablePrefix,
    messages[humanIndex]!,
    ...misplacedSteps,
    ...messages.slice(humanIndex + 1),
  ];
}

/**
 * Keep a run-scoped ledger of every visible message that reached a committed
 * UI frame. Live checkpoint windows can roll forward between two
 * summarization events; replacing this ledger with only the newest window
 * would make the intervening steps impossible to rescue at the next
 * RemoveMessage(ALL).
 *
 * The newest visible copy wins by identity without moving its established
 * position. Explicitly superseded messages are removed so regeneration cannot
 * revive an answer that the UI intentionally hid.
 */
export function mergeRenderedMessageLedger(
  previouslyRenderedMessages: Message[],
  visibleMessages: Message[],
  supersededMessageIds: ReadonlySet<string> = new Set<string>(),
): Message[] {
  const isEligible = (message: Message) =>
    messageIdentity(message) !== undefined &&
    (!message.id || !supersededMessageIds.has(message.id));
  const retainedPrevious =
    supersededMessageIds.size === 0
      ? previouslyRenderedMessages.filter(
          (message) => messageIdentity(message) !== undefined,
        )
      : previouslyRenderedMessages.filter(isEligible);
  const eligibleVisibleMessages = visibleMessages.filter(isEligible);
  if (retainedPrevious.length === 0) {
    return eligibleVisibleMessages;
  }
  return mergeMessages(retainedPrevious, eligibleVisibleMessages, []);
}

/**
 * Derive the live turns that context summarization is about to drop and that
 * therefore need a short-lived visual bridge until run-event history catches up.
 *
 * Summarization emits `RemoveMessage(ALL)` + a hidden summary + the retained
 * tail. Everything in the current live thread that is absent from the retained
 * visible window is being removed; we keep those (minus the summary control
 * messages already tracked) so the UI can still show the full conversation
 * (#3825). Comparing identities instead of slicing at the first retained
 * message also handles a protected early input followed by a recent tail.
 */
export function computeSummarizationTransientMessages(
  currentMessages: Message[],
  summarizationMessages: Message[],
  summarizedMessageIds: ReadonlySet<string>,
  previouslyRenderedMessages: Message[] = EMPTY_MESSAGES,
): Message[] {
  const retainedVisibleIdentities = new Set(
    summarizationMessages
      .filter((message) => message.type !== "remove")
      .filter((message) => !isHiddenFromUIMessage(message))
      .map(messageIdentity)
      .filter(isNonEmptyString),
  );

  // Updates can outrun React while the SDK applies RemoveMessage(ALL). In that
  // case currentMessages may already be the retained post-compaction window
  // even though the previous committed UI frame still showed the removed
  // processing steps. Use that frame as the chronological base, then overlay
  // fresher live copies. This rescues only messages the user actually saw and
  // preserves the unloaded-history-gap protection in the bridge resolver.
  const captureMessages =
    previouslyRenderedMessages.length > 0
      ? mergeMessages(previouslyRenderedMessages, currentMessages, [])
      : currentMessages;
  const moved: Message[] = [];
  for (const message of captureMessages) {
    const identity = messageIdentity(message);
    if (identity && retainedVisibleIdentities.has(identity)) {
      continue;
    }
    if (!summarizedMessageIds.has(message.id ?? "")) {
      moved.push(message);
    }
  }
  return moved;
}

/**
 * Overlay messages rescued from context summarization on top of the
 * (possibly stale) visible history so the merged view never drops them.
 *
 * Background (#3825): after summarization the backend removes every live
 * message (`RemoveMessage(ALL)`) while canonical run events can still be
 * waiting for the journal flush/refetch lifecycle. Reading the captured turns
 * from a synchronous transient buffer keeps the merge correct during that gap.
 *
 * Canonical history is cursor-paginated from newest to oldest. A rescued turn
 * can therefore be older than the first row in the currently loaded page even
 * though both came from the same pre-compression checkpoint. ``bridgeOrder``
 * retains identities that canonical history has already confirmed so missing
 * rescued turns can be inserted next to an overlapping anchor instead of being
 * blindly appended after the newest page. Canonical copies always win.
 */
export function resolveTransientHistoryBridge(
  visibleHistory: Message[],
  transientMessages: Message[],
  bridgeOrder: readonly string[] = transientMessages
    .map(messageIdentity)
    .filter(isNonEmptyString),
  previouslyRenderedOrder: readonly string[] = EMPTY_MESSAGE_IDENTITIES,
): Message[] {
  if (transientMessages.length === 0) {
    return visibleHistory;
  }
  const presentIdentities = new Set(
    visibleHistory.map(messageIdentity).filter(isNonEmptyString),
  );
  const missing = transientMessages.filter((message) => {
    const identity = messageIdentity(message);
    // Identity-less messages are intentionally skipped: without a stable
    // identity they cannot be matched against history to drain or dedupe, so
    // overlaying them would risk a permanent duplicate. Canonical history will
    // surface them after the run journal is flushed and the page refetches.
    return identity !== undefined && !presentIdentities.has(identity);
  });
  if (missing.length === 0) {
    return visibleHistory;
  }

  // Trusted seq outranks identity anchors — the same position priority
  // mergeMessages applies. A rescued message whose seq is known lands exactly
  // where the feed places it, even when no bridge identity overlaps the
  // loaded window; anchor weaving below remains the fallback for entries
  // without a trustworthy position.
  const seqPositioned: Message[] = [];
  const unpositioned: Message[] = [];
  for (const message of missing) {
    if (trustedMessageSeq(message) !== undefined) {
      seqPositioned.push(message);
    } else {
      unpositioned.push(message);
    }
  }
  // Place rescued seq rows first so weaving can anchor unsequenced
  // neighbors to them without a later insertion reversing their order.
  const positionedHistory = insertByTrustedSeq(visibleHistory, seqPositioned);
  const anchorIdentities = new Set(
    positionedHistory.map(messageIdentity).filter(isNonEmptyString),
  );
  const missingByIdentity = new Map(
    unpositioned.flatMap((message) => {
      const identity = messageIdentity(message);
      return identity ? [[identity, message] as const] : [];
    }),
  );
  // This mirrors mergeMessages' identity-anchor weaving shape, but transient
  // messages never replace canonical copies and identity-less entries are
  // intentionally excluded to avoid permanent duplicates.
  const beforeAnchor = new Map<string, Message[]>();
  const emittedMissingIdentities = new Set<string>();
  const previouslyRenderedIndex = new Map(
    previouslyRenderedOrder.map((identity, index) => [identity, index]),
  );
  let pending: Message[] = [];
  let lastAnchorIdentity: string | undefined;

  for (const identity of bridgeOrder) {
    if (anchorIdentities.has(identity)) {
      if (pending.length > 0) {
        // A rescued seq anchor preserves its captured prefix even if React
        // has not rendered it yet. Only a leading prefix anchored to loaded
        // history needs proof that it does not span an unloaded cursor gap.
        if (
          lastAnchorIdentity !== undefined ||
          !presentIdentities.has(identity)
        ) {
          beforeAnchor.set(identity, [
            ...(beforeAnchor.get(identity) ?? []),
            ...pending,
          ]);
        } else {
          const anchorRenderIndex = previouslyRenderedIndex.get(identity);
          if (anchorRenderIndex !== undefined) {
            const safeRenderedPrefix = pending
              .filter((message) => {
                const pendingIdentity = messageIdentity(message);
                const renderIndex = pendingIdentity
                  ? previouslyRenderedIndex.get(pendingIdentity)
                  : undefined;
                return (
                  renderIndex !== undefined && renderIndex < anchorRenderIndex
                );
              })
              .sort((left, right) => {
                const leftIndex =
                  previouslyRenderedIndex.get(messageIdentity(left) ?? "") ??
                  Number.MAX_SAFE_INTEGER;
                const rightIndex =
                  previouslyRenderedIndex.get(messageIdentity(right) ?? "") ??
                  Number.MAX_SAFE_INTEGER;
                return leftIndex - rightIndex;
              });
            if (safeRenderedPrefix.length > 0) {
              beforeAnchor.set(identity, safeRenderedPrefix);
            }
          }
        }
      }
      pending = [];
      lastAnchorIdentity = identity;
      continue;
    }
    const message = missingByIdentity.get(identity);
    if (message && !emittedMissingIdentities.has(identity)) {
      pending.push(message);
      emittedMissingIdentities.add(identity);
    }
  }

  // No bridge identity overlaps a positioned row. This is the original
  // persistence-gap case: loaded history is older and the rescued live turns
  // belong after it.
  if (!lastAnchorIdentity) {
    return [...positionedHistory, ...unpositioned];
  }

  // A candidate added before its ordering snapshot (or carrying an identity
  // absent from that snapshot) cannot be anchored. Keep it in capture order at
  // the trailing edge of the anchored bridge rather than dropping it.
  for (const message of unpositioned) {
    const identity = messageIdentity(message);
    if (identity && !emittedMissingIdentities.has(identity)) {
      pending.push(message);
      emittedMissingIdentities.add(identity);
    }
  }

  const resolved: Message[] = [];
  for (const message of positionedHistory) {
    const identity = messageIdentity(message);
    if (identity) {
      resolved.push(...(beforeAnchor.get(identity) ?? []));
    }
    resolved.push(message);
    if (identity === lastAnchorIdentity) {
      resolved.push(...pending);
    }
  }
  return resolved;
}

export function mergeTransientHistoryBridge(
  currentBridge: Message[],
  capturedMessages: Message[],
): Message[] {
  const merged = dedupeMessagesByIdentity(currentBridge);
  const indexByIdentity = new Map<string, number>();
  merged.forEach((message, index) => {
    const identity = messageIdentity(message);
    if (identity) {
      indexByIdentity.set(identity, index);
    }
  });

  for (const captured of dedupeMessagesByIdentity(capturedMessages)) {
    const identity = messageIdentity(captured);
    const existingIndex = identity ? indexByIdentity.get(identity) : undefined;
    if (existingIndex === undefined) {
      if (identity) {
        indexByIdentity.set(identity, merged.length);
      }
      merged.push(captured);
      continue;
    }

    const existing = merged[existingIndex];
    if (
      existing &&
      (!isHiddenFromUIMessage(captured) || isHiddenFromUIMessage(existing))
    ) {
      // Refresh the buffered snapshot without moving its first-known
      // chronological position — and without dropping a trusted position the
      // earlier copy already carried. Repeated compression can recapture
      // protected prefix messages before a newer tail; a refresh without seq
      // must not reset the position the bridge resolver relies on.
      const existingSeq = trustedMessageSeq(existing);
      const capturedSeq = trustedMessageSeq(captured);
      const keptSeq =
        existingSeq !== undefined &&
        (capturedSeq === undefined || existingSeq < capturedSeq)
          ? existingSeq
          : capturedSeq;
      merged[existingIndex] =
        keptSeq !== undefined && capturedSeq !== keptSeq
          ? ({
              ...captured,
              additional_kwargs: {
                ...captured.additional_kwargs,
                [MESSAGE_SEQ_KEY]: keptSeq,
              },
            } as Message)
          : captured;
    }
  }
  return merged;
}

/**
 * Preserve the complete checkpoint-relative identity order independently from
 * bridge candidates. Confirmed candidates are pruned from the render buffer,
 * but their identities remain useful as non-rendering pagination anchors.
 */
export function mergeTransientHistoryBridgeOrder(
  currentOrder: readonly string[],
  capturedMessages: Message[],
): readonly string[] {
  const capturedOrder = dedupeMessagesByIdentity(capturedMessages)
    .map(messageIdentity)
    .filter(isNonEmptyString);
  // Clone lazily and return the input when nothing is appended: this runs per
  // render while the bridge is active, and a fresh array would invalidate the
  // coalesced render memo on every chunk (#4409 Phase 1).
  let merged: string[] | null = null;
  const seen = new Set(currentOrder);
  for (const identity of capturedOrder) {
    if (!seen.has(identity)) {
      seen.add(identity);
      (merged ??= [...currentOrder]).push(identity);
    }
  }
  return merged ?? currentOrder;
}

export function resolveThreadTransientHistoryBridge(
  visibleHistory: Message[],
  transientMessages: Message[],
  bridgeThreadId: string | null,
  currentThreadId: string | null | undefined,
  bridgeOrder?: readonly string[],
  previouslyRenderedOrder?: readonly string[],
): Message[] {
  if (!bridgeThreadId || bridgeThreadId !== currentThreadId) {
    return visibleHistory;
  }
  return resolveTransientHistoryBridge(
    visibleHistory,
    transientMessages,
    bridgeOrder,
    previouslyRenderedOrder,
  );
}

/**
 * Drop transient-buffer entries that canonical history has already
 * absorbed. This keeps the buffer a transient bridge across the async gap
 * rather than a second long-lived source of truth — otherwise a stale copy
 * could resurrect a message that history later filtered out (e.g. a superseded
 * or regenerated run).
 */
export function pruneConfirmedTransientMessages(
  transientMessages: Message[],
  visibleHistory: Message[],
): Message[] {
  if (transientMessages.length === 0) {
    return transientMessages;
  }
  const confirmedIdentities = new Set(
    visibleHistory.map(messageIdentity).filter(isNonEmptyString),
  );
  return transientMessages.filter((message) => {
    const identity = messageIdentity(message);
    return !identity || !confirmedIdentities.has(identity);
  });
}

/**
 * Human-message baseline for a prepared replay (regenerate / edit).
 *
 * A replay masks the turn it supersedes, so those messages leave the live
 * message list the moment the mask is applied. Baselining on the pre-mask count
 * means the replacement only ever restores the count instead of exceeding it,
 * and the optimistic copy is never recognised as confirmed. That matters for
 * the first turn of a thread, where the runtime re-keys the replacement message
 * so identity comparison cannot stand in for the count either.
 */
export function countHumanMessagesExcludingSuperseded(
  messages: Message[],
  supersededMessageIds: readonly string[],
): number {
  const superseded = new Set(supersededMessageIds);
  return messages.filter(
    (message) =>
      message.type === "human" && (!message.id || !superseded.has(message.id)),
  ).length;
}

export function getVisibleOptimisticMessages(
  optimisticMessages: Message[],
  previousHumanMessageCount: number,
  currentHumanMessageCount: number,
): Message[] {
  if (
    optimisticMessages.some((message) => message.type === "human") &&
    currentHumanMessageCount > previousHumanMessageCount
  ) {
    return [];
  }
  return optimisticMessages;
}

export function areOptimisticMessagesConfirmed(
  optimisticMessages: Message[],
  persistedMessages: Message[],
): boolean {
  const optimisticIdentities = optimisticMessages
    .map(messageIdentity)
    .filter(isNonEmptyString);
  if (optimisticIdentities.length === 0) {
    return false;
  }
  const persistedIdentities = new Set(
    persistedMessages.map(messageIdentity).filter(isNonEmptyString),
  );
  return optimisticIdentities.every((identity) =>
    persistedIdentities.has(identity),
  );
}

export function getSummarizationMiddlewareMessages(
  data: unknown,
): Message[] | undefined {
  if (typeof data !== "object" || data === null) {
    return undefined;
  }

  for (const [key, update] of Object.entries(data)) {
    if (!SUMMARIZATION_MIDDLEWARE_UPDATE_KEYS.has(key)) {
      continue;
    }
    if (typeof update !== "object" || update === null) {
      continue;
    }

    const messages = Reflect.get(update, "messages");
    if (Array.isArray(messages)) {
      return [...messages] as Message[];
    }
  }

  return undefined;
}

export const STREAM_RENDER_COALESCE_MS = 80;

export type CoalesceDecision =
  | { action: "flush-now" }
  | { action: "schedule"; delayMs: number }
  | { action: "wait" };

/**
 * Decide how an incoming stream update reaches the rendered snapshot: flush
 * immediately once a full interval has elapsed (leading edge), otherwise
 * schedule exactly one trailing flush for the interval remainder. Unlike a
 * debounce, the delay never extends past the interval, so a dense stream can
 * never starve rendering.
 */
export function decideCoalesce(
  nowMs: number,
  lastFlushMs: number,
  intervalMs: number,
  hasPendingTimer: boolean,
): CoalesceDecision {
  if (nowMs - lastFlushMs >= intervalMs) {
    return { action: "flush-now" };
  }
  if (hasPendingTimer) {
    return { action: "wait" };
  }
  return { action: "schedule", delayMs: intervalMs - (nowMs - lastFlushMs) };
}

/**
 * While a run is streaming, expose the messages array as a snapshot that
 * updates at most once per interval instead of once per SSE chunk, so the
 * merge/group/render pipeline runs per frame budget rather than per token
 * (#4409 Phase 1). When the stream is idle the latest array passes straight
 * through, keeping non-stream updates immediate.
 */
function sameMessageArray(a: Message[], b: Message[]): boolean {
  return (
    a === b ||
    (a.length === b.length && a.every((message, index) => message === b[index]))
  );
}

export function useCoalescedStreamMessages(
  messages: Message[],
  isStreaming: boolean,
  intervalMs: number = STREAM_RENDER_COALESCE_MS,
): Message[] {
  // `null` means "no snapshot belongs to the current stream": the live array is
  // returned until the leading-edge flush lands, so a snapshot left over from an
  // earlier stream can never be painted. This hook outlives thread switches (the
  // chat page deliberately avoids re-mounting, see its `onStart` comment), so a
  // retained snapshot would otherwise be another thread's messages.
  const [snapshot, setSnapshot] = useState<Message[] | null>(null);
  const latestRef = useRef(messages);
  latestRef.current = messages;
  // Monotonic clock: a wall-clock step (NTP, sleep/wake) between two reads
  // would otherwise be added to the remaining interval and stall the flush for
  // the length of the jump. -Infinity means "never flushed", so the first
  // update of a stream always takes the leading edge.
  const lastFlushRef = useRef(Number.NEGATIVE_INFINITY);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // Every publication goes through the shallow-equality guard: inputs whose
  // identity churns without content change (the SDK getter mints fresh arrays)
  // must not re-trigger renders, or this effect would setState-loop.
  const publish = useCallback(() => {
    setSnapshot((previous) =>
      previous !== null && sameMessageArray(previous, latestRef.current)
        ? previous
        : latestRef.current,
    );
  }, []);

  const clearPendingFlush = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  useEffect(() => {
    if (!isStreaming) {
      clearPendingFlush();
      // Drop the flush baseline so the leading edge is per stream rather than
      // per hook instance: a run starting within one interval of the previous
      // one must not have its first frame deferred. Dropping the snapshot with
      // it costs one render per stream end, versus one per idle message change
      // if the snapshot were instead kept in sync while nothing reads it.
      lastFlushRef.current = Number.NEGATIVE_INFINITY;
      setSnapshot((previous) => (previous === null ? previous : null));
      return;
    }
    const now = performance.now();
    const decision = decideCoalesce(
      now,
      lastFlushRef.current,
      intervalMs,
      timerRef.current !== null,
    );
    if (decision.action === "flush-now") {
      // A trailing timer can still be armed here: timers fire late under
      // main-thread load, which is exactly when a chunk overtakes one. Leaving
      // it would publish a second time and slip the next interval forward.
      clearPendingFlush();
      lastFlushRef.current = now;
      publish();
    } else if (decision.action === "schedule") {
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        // Read the clock again: timers fire late under load, and the next
        // interval must start from the real flush.
        lastFlushRef.current = performance.now();
        publish();
      }, decision.delayMs);
    }
  }, [messages, isStreaming, intervalMs, publish, clearPendingFlush]);

  useEffect(
    () => () => {
      if (timerRef.current !== null) {
        clearTimeout(timerRef.current);
      }
    },
    [],
  );

  return isStreaming && snapshot !== null ? snapshot : messages;
}

function mergeRunCreatedThread(
  snapshot: AgentThread,
  cached: AgentThread,
): AgentThread {
  return {
    ...snapshot,
    ...cached,
    metadata: { ...snapshot.metadata, ...cached.metadata },
    values: { ...snapshot.values, ...cached.values },
  };
}

export function upsertThreadInSearchCache(
  queryClient: QueryClient,
  thread: AgentThread,
) {
  queryClient.setQueriesData(
    {
      queryKey: ["threads", "search"],
      exact: false,
    },
    (oldData: Array<AgentThread> | undefined) => {
      if (!oldData) {
        return [thread];
      }

      const existingIndex = oldData.findIndex(
        (t) => t.thread_id === thread.thread_id,
      );
      if (existingIndex === -1) {
        return [thread, ...oldData];
      }

      return oldData.map((t, index) => {
        if (index !== existingIndex) {
          return t;
        }
        return mergeRunCreatedThread(thread, t);
      });
    },
  );
}

export function upsertThreadInInfiniteCache(
  queryClient: QueryClient,
  thread: AgentThread,
) {
  // Run-created snapshots do not carry archive metadata. Let the server
  // decide membership instead of injecting a running chat into both views.
  const hasArchiveFilter = ({ queryKey }: { queryKey: readonly unknown[] }) =>
    typeof (queryKey[2] as InfiniteThreadsParams | undefined)?.archived ===
    "boolean";
  void queryClient.invalidateQueries({
    queryKey: INFINITE_THREADS_QUERY_KEY_PREFIX,
    predicate: hasArchiveFilter,
  });
  queryClient.setQueriesData(
    {
      queryKey: INFINITE_THREADS_QUERY_KEY_PREFIX,
      exact: false,
      predicate: (query) => !hasArchiveFilter(query),
    },
    (oldData: InfiniteThreadsData | undefined) => {
      if (!oldData) {
        return oldData;
      }

      const merged = oldData.pages.map((page) => ({
        ...page,
        threads: page.threads.map((t) =>
          t.thread_id === thread.thread_id
            ? mergeRunCreatedThread(thread, t)
            : t,
        ),
      }));

      const exists = merged.some((page) =>
        page.threads.some((t) => t.thread_id === thread.thread_id),
      );
      if (exists) {
        return { ...oldData, pages: merged };
      }

      const firstPage = merged[0] ?? {
        threads: [],
        hiddenCount: 0,
        hasMore: false,
      };
      const restPages = merged.slice(1);
      return {
        ...oldData,
        pages: [
          { ...firstPage, threads: [thread, ...firstPage.threads] },
          ...restPages,
        ],
      };
    },
  );
}

export function invalidateStoppedThreadCaches(
  queryClient: QueryClient,
  threadId: string | null | undefined,
  isMock = false,
) {
  void queryClient.invalidateQueries({ queryKey: ["threads", "search"] });
  void queryClient.invalidateQueries({
    queryKey: INFINITE_THREADS_QUERY_KEY_PREFIX,
  });
  // A finished run updates the title/recency the project page thread list
  // shows ([...PROJECTS_QUERY_KEY, "threads", id, ...]).
  void queryClient.invalidateQueries({
    queryKey: [...PROJECTS_QUERY_KEY, "threads"],
  });

  if (!threadId || isMock) {
    return;
  }

  void queryClient.invalidateQueries({ queryKey: ["thread", threadId] });
  void queryClient.invalidateQueries({
    queryKey: ["tool-approvals"],
    predicate: (query) => query.queryKey[2] === threadId,
  });
  void queryClient.invalidateQueries({ queryKey: runInputsKey(threadId) });
  void queryClient.invalidateQueries({
    queryKey: threadHistoryQueryKey(threadId),
  });
  void queryClient.invalidateQueries({
    queryKey: ["thread", "metadata", threadId, isMock],
  });
  // The chat's usage observer owns the terminal read and its bounded recheck.
  // Stop also refreshes these caches later, possibly during the next run.
}

export const STOP_THREAD_FINALIZATION_REFETCH_DELAY_MS = 1500;

function scheduleStoppedThreadFinalizationRefetch(
  queryClient: QueryClient,
  threadId: string | null | undefined,
  isMock = false,
) {
  if (isMock) {
    return;
  }
  globalThis.setTimeout(() => {
    invalidateStoppedThreadCaches(queryClient, threadId, isMock);
  }, STOP_THREAD_FINALIZATION_REFETCH_DELAY_MS);
}

export async function stopThreadAndInvalidateCaches(
  queryClient: QueryClient,
  stop: () => Promise<void> | void,
  threadId: string | null | undefined,
  isMock = false,
) {
  try {
    await stop();
  } finally {
    invalidateStoppedThreadCaches(queryClient, threadId, isMock);
    scheduleStoppedThreadFinalizationRefetch(queryClient, threadId, isMock);
  }
}

function getStreamErrorMessage(error: unknown): string {
  if (typeof error === "string" && error.trim()) {
    return error;
  }
  if (error instanceof Error && error.message.trim()) {
    return error.message;
  }
  if (typeof error === "object" && error !== null) {
    const message = Reflect.get(error, "message");
    if (typeof message === "string" && message.trim()) {
      return message;
    }
    const nestedError = Reflect.get(error, "error");
    if (nestedError instanceof Error && nestedError.message.trim()) {
      return nestedError.message;
    }
    if (typeof nestedError === "string" && nestedError.trim()) {
      return nestedError;
    }
  }
  return "Request failed.";
}

async function readResponseErrorMessage(
  response: Response,
  fallback = "Request failed.",
) {
  try {
    const data = await response.json();
    if (typeof data?.detail === "string" && data.detail.trim()) {
      return data.detail;
    }
  } catch {
    // Use the fallback below when the response body is not JSON.
  }
  return response.statusText || fallback;
}

function getHttpStatus(error: unknown): number | undefined {
  if (typeof error !== "object" || error === null) {
    return undefined;
  }

  const status = Reflect.get(error, "status");
  if (typeof status === "number") {
    return status;
  }

  const response = Reflect.get(error, "response");
  if (typeof response === "object" && response !== null) {
    const responseStatus = Reflect.get(response, "status");
    if (typeof responseStatus === "number") {
      return responseStatus;
    }
  }

  return undefined;
}

export function getStreamErrorToastMessage(
  error: unknown,
  t: Translations,
  showApprovalErrors = false,
): string {
  // The run's error event names the exception; a full sandbox pool is
  // temporary, so say so instead of showing the provider's raw text.
  if (
    typeof error === "object" &&
    error !== null &&
    (Reflect.get(error, "name") === "SandboxCapacityExceededError" ||
      Reflect.get(error, "code") === "SANDBOX_CAPACITY_EXCEEDED")
  ) {
    return t.conversation.sandboxBusy;
  }
  const status = getHttpStatus(error);
  if (status !== undefined && status >= 500 && status < 600) {
    console.warn("Chat stream request failed:", getStreamErrorMessage(error));
    return t.conversation.streamServerError(status);
  }

  const message = getStreamErrorMessage(error);
  if (showApprovalErrors) {
    const errorText = `${JSON.stringify(error) ?? ""} ${message}`;
    if (errorText.includes("hitl_approval_disabled")) {
      return t.humanInput.approval.featureDisabled;
    }
    if (errorText.includes("no_pending_approval")) {
      return t.humanInput.approval.noPending;
    }
  }
  return message;
}

function isThreadMissingError(error: unknown): boolean {
  const status = getHttpStatus(error);
  // Treat 403 like 404 here to avoid disclosing whether an inaccessible thread
  // exists; callers redirect stale/inaccessible URLs back to a blank chat.
  return status === 403 || status === 404;
}

// Gateway run order retains microseconds. Date.parse normalizes the zone
// but discards the last three digits of the fractional second.
function runStartMicros(value?: string) {
  const ms = parseRunStartTime(value);
  if (ms === null) return null;
  const fraction = value?.match(/\.(\d+)/)?.[1] ?? "";
  return ms * 1000 + Number(fraction.padEnd(6, "0").slice(3, 6));
}

type InterruptRead = { threadId: string; started: number; received: number };
let threadInterruptSeq = 0;

// Only snapshots actually exposed by the SDK or Query can affect approval order.
const interruptReads = new WeakMap<object, InterruptRead>();

function nextThreadInterruptSeq(): number {
  return ++threadInterruptSeq;
}

function getInterruptRead(
  snapshot: unknown,
  threadId: string | null | undefined,
) {
  if (!snapshot || typeof snapshot !== "object") return undefined;
  const read = interruptReads.get(snapshot);
  return read?.threadId === threadId ? read : undefined;
}

function conflictingApprovals(
  head: ThreadState<AgentThreadState>,
  restInterrupts: unknown,
): boolean {
  const historyIds = new Set(
    extractHitlApprovalRequests(
      head.tasks?.flatMap((task) => task.interrupts),
    ).map((request) => request.request_id),
  );
  const rest = extractHitlApprovalRequests(restInterrupts);
  return (
    historyIds.size !== rest.length ||
    rest.some((request) => !historyIds.has(request.request_id)) ||
    (rest.length === 0 && head.next?.includes(APPROVAL_NODE))
  );
}

// The SDK only checks session storage on mount. A response can arrive
// between mounting the returning view and processing the old POST headers.
const lateAdmissions = new Set<(threadId: string, runId: string) => void>();

// Only the SDK can reconstruct messages from incremental frames. Sample its
// values while the reader owns them, including hydration before a rejoin.
class ReaderSnapshot {
  constructor(
    readonly thread_id: string,
    readonly run_id: string,
    readonly proof?: RecoveryProof,
  ) {}
}

function withUnmountAbortClient<T extends ReturnType<typeof getAPIClient>>(
  baseClient: T,
  getUnmountSignal: () => AbortSignal | undefined,
): T {
  const runs = baseClient?.runs;
  const threads = baseClient?.threads;
  const wrapRuns =
    !!runs &&
    (typeof runs.joinStream === "function" ||
      typeof runs.stream === "function");
  const wrapHistory = !!threads && typeof threads.getHistory === "function";
  const wrapCreate = !!threads && typeof threads.create === "function";
  if (!wrapRuns && !wrapHistory && !wrapCreate) {
    return baseClient;
  }
  async function* scopedStream<TPart extends { event: string }>(
    parent: AbortSignal | undefined,
    open: (signal?: AbortSignal) => AsyncIterable<TPart>,
    owner: { thread_id: string | null; run_id?: string },
  ) {
    // The fallback for AbortSignal.any removes its listeners on abort.
    // End this subscription when the iterator closes, even on success.
    const lifetime = new AbortController();
    try {
      const unmount = getUnmountSignal();
      // A clean EOF makes the SDK refresh history and deliver onFinish.
      // Abandoned sends must not report the previous answer as a new one.
      if (unmount?.aborted) throw new DOMException("Aborted", "AbortError");
      const signal = combineAbortSignals(parent, unmount, lifetime.signal);
      const snapshot = (proof?: RecoveryProof) =>
        owner.thread_id && owner.run_id && !signal?.aborted
          ? {
              event: "custom" as const,
              data: new ReaderSnapshot(owner.thread_id, owner.run_id, proof),
            }
          : undefined;
      // Capture full replacements immediately. Coalesce incremental frames
      // until the next replacement or disconnect, never per token.
      let incremental = false;
      try {
        for await (const part of open(signal)) {
          if (
            incremental &&
            (part.event === "values" || part.event === "error")
          ) {
            const prior = snapshot();
            if (prior) yield prior;
          }
          const proof =
            part.event === "values" && owner.run_id
              ? recoveryProof(Reflect.get(part, "data"), owner.run_id)
              : undefined;
          yield part;
          if (part.event === "values") {
            incremental = false;
            const current = snapshot(proof);
            if (current) yield current;
          } else if (part.event === "messages" || part.event === "updates")
            incremental = true;
        }
      } catch (error) {
        const current = incremental && snapshot();
        if (current) yield current;
        throw error;
      }
      const current = incremental && snapshot();
      if (current) yield current;
      if (unmount?.aborted) throw new DOMException("Aborted", "AbortError");
    } finally {
      lifetime.abort();
    }
  }
  const wrappedClient = Object.create(baseClient) as T;
  if (wrapRuns) {
    const wrappedRuns = Object.create(runs) as typeof runs;
    if (typeof runs.joinStream === "function") {
      wrappedRuns.joinStream = ((
        threadId: Parameters<typeof runs.joinStream>[0],
        runId: Parameters<typeof runs.joinStream>[1],
        options?: Parameters<typeof runs.joinStream>[2],
      ) => {
        const nextOptions =
          options instanceof AbortSignal ? { signal: options } : options;
        return scopedStream(
          nextOptions?.signal,
          (signal) =>
            runs.joinStream(threadId, runId, { ...nextOptions, signal }),
          { thread_id: threadId ?? null, run_id: runId },
        );
      }) as typeof runs.joinStream;
    }
    if (typeof runs.stream === "function") {
      wrappedRuns.stream = ((
        threadId: Parameters<typeof runs.stream>[0],
        assistantId: Parameters<typeof runs.stream>[1],
        payload?: Parameters<typeof runs.stream>[2],
      ) => {
        const owner: { thread_id: string | null; run_id?: string } = {
          thread_id: threadId,
        };
        return scopedStream(
          payload?.signal,
          (signal) =>
            runs.stream(threadId, assistantId, {
              ...payload,
              signal,
              onRunCreated(meta) {
                if (!signal?.aborted) {
                  owner.thread_id = meta.thread_id ?? threadId;
                  owner.run_id = meta.run_id;
                  return payload?.onRunCreated?.(meta);
                }
                // Admission can win the race with unmount. Preserve the server
                // run for a return visit without invoking the abandoned page or
                // overwriting another reader's pointer. Explicit Stop is separate.
                if (
                  threadId &&
                  getUnmountSignal()?.aborted &&
                  !payload?.signal?.aborted &&
                  (!meta.thread_id || meta.thread_id === threadId) &&
                  !readReconnectRun(threadId)
                ) {
                  rememberReconnectRun(threadId, meta.run_id);
                  for (const receive of lateAdmissions)
                    receive(threadId, meta.run_id);
                }
                throw new DOMException("Aborted", "AbortError");
              },
            }),
          owner,
        );
      }) as typeof runs.stream;
    }
    wrappedClient.runs = wrappedRuns;
  }
  if (wrapHistory || wrapCreate) {
    const wrappedThreads = Object.create(threads) as typeof threads;
    if (wrapHistory) {
      wrappedThreads.getHistory = (async (
        historyThreadId: Parameters<typeof threads.getHistory>[0],
        options?: Parameters<typeof threads.getHistory>[1],
      ) => {
        const started = nextThreadInterruptSeq();
        const result = await threads.getHistory(historyThreadId, options);
        if (result[0]) {
          interruptReads.set(result[0], {
            threadId: historyThreadId,
            started,
            received: nextThreadInterruptSeq(),
          });
        }
        return result;
      }) as typeof threads.getHistory;
    }
    if (wrapCreate) {
      wrappedThreads.create = async (payload) => {
        // A late create would bind the abandoned view and submit its message.
        // The SDK retries browser aborts unless the message starts with AbortError.
        const controller = new AbortController();
        const cancelled = new DOMException(
          "AbortError: thread creation cancelled",
          "AbortError",
        );
        const abort = () => controller.abort(cancelled);
        const signals = [payload?.signal, getUnmountSignal()];
        if (signals.some((signal) => signal?.aborted)) throw cancelled;
        for (const signal of signals)
          signal?.addEventListener("abort", abort, { once: true });
        try {
          const created = await threads.create({
            ...payload,
            signal: controller.signal,
          });
          if (controller.signal.aborted) throw cancelled;
          return created;
        } finally {
          for (const signal of signals)
            signal?.removeEventListener("abort", abort);
        }
      };
    }
    wrappedClient.threads = wrappedThreads;
  }
  return wrappedClient;
}

export function useThreadStream({
  threadId,
  displayThreadId,
  assistantId = "lead_agent",
  context,
  isMock,
  hiddenFromThreadLists = false,
  onSend,
  onStart,
  onFinish,
  restInterrupts,
  restInterruptsLoading = false,
  restInterruptsError = false,
  restInterruptsUpdatedAt,
}: ThreadStreamOptions) {
  const { t, locale } = useI18n();
  const bootstrap = context.is_bootstrap === true;
  const currentViewThreadId = displayThreadId ?? threadId ?? null;
  const currentViewThreadIdRef = useRef(currentViewThreadId);
  currentViewThreadIdRef.current = currentViewThreadId;
  // Optimistic messages shown before the server stream responds.
  const [optimisticMessages, setOptimisticMessages] = useState<Message[]>([]);
  const [optimisticThreadId, setOptimisticThreadId] = useState<string | null>(
    null,
  );
  const [liveMessagesThreadId, setLiveMessagesThreadId] = useState<
    string | null
  >(null);
  const [pendingSupersededRunIds, setPendingSupersededRunIds] = useState<
    ReadonlySet<string>
  >(() => new Set());
  const [pendingSupersededMessageIds, setPendingSupersededMessageIds] =
    useState<ReadonlySet<string>>(() => new Set());
  const [isUploading, setIsUploading] = useState(false);
  // Track the thread ID that is currently streaming to handle thread changes during streaming
  const [onStreamThreadId, setOnStreamThreadId] = useState(() => threadId);
  // Ref to track current thread ID across async callbacks without causing re-renders,
  // and to allow access to the current thread id in onUpdateEvent
  const threadIdRef = useRef<string | null>(threadId ?? null);
  const startedRef = useRef(false);
  const pendingPreparedReplayRef = useRef<PendingPreparedReplayMask | null>(
    null,
  );
  const listeners = useRef({
    onSend,
    onStart,
    onFinish,
  });
  const [answeredApprovalState, setAnsweredApprovalState] = useState<{
    threadId: string | null;
    requestIds: Set<string>;
  }>({ threadId: null, requestIds: new Set() });
  const pendingApprovalSubmissionRef = useRef<PendingApprovalSubmission | null>(
    null,
  );
  const timedOutApprovalSubmissionRef = useRef<{
    threadId: string;
    requestId: string;
  } | null>(null);
  const liveInterruptRef = useRef<unknown>(undefined);
  const restInterruptsRef = useRef<unknown>(restInterrupts);
  restInterruptsRef.current = restInterrupts;

  const settlePendingApproval = useCallback((accepted: boolean) => {
    const pending = pendingApprovalSubmissionRef.current;
    if (!pending) return;
    pendingApprovalSubmissionRef.current = null;
    clearTimeout(pending.timeout);
    pending.resolve(accepted);
  }, []);
  const pausedRunContextsRef = useRef(new Map<string, PausedRunContext>());

  const {
    messages: history,
    hasMore: hasMoreHistory,
    loadMore: loadMoreHistory,
    loading: isHistoryLoading,
  } = useThreadHistory(onStreamThreadId ?? "", {
    enabled: !isMock,
    pendingSupersededRunIds,
  });
  const queryClient = useQueryClient();
  const [statusInterval, setStatusInterval] = useState<number | false>(false);
  const runInputAccount = useContext(AuthQueryScopeContext);
  const completedRunIdsRef = useRef(new Set<string>());
  // One snapshot for the render and for callbacks captured by the SDK.
  // A POST can start before it has an ID. Keep the prior observation until
  // admission, but give the new request exclusive ownership of SDK Stop.
  type RunIdentity = { thread_id: string; run_id: string | null };
  type RunWatch = {
    thread_id: string;
    run_id?: string | null;
    anonymousFinish?: symbol;
    messageId?: string;
    // Admission of a new POST is independent of progress on the prior run.
    submission?: {
      phase: "posting" | "uncertain";
      continuation?: Continuation;
      messageId?: string;
      onAdmission?: SendMessageOptions["onAdmission"];
    };
    rejoined?: boolean;
    continuation?: Continuation;
    deferredHead?: AgentThreadState;
    deferredCheckpoint?: ReturnType<typeof historyCheckpoint>;
    live?: { current?: AgentThreadState; proof?: RecoveryProof };
    unavailable?: boolean;
    preflightStart?: number | null;
    source:
      | "submitted"
      | "native"
      | "joined"
      | "status"
      | "unavailable"
      | "missing"
      | "finished";
    priorRuns?: number;
    postedSteers?: RunInput[];
    priorInputs?: Awaited<ReturnType<typeof fetchRunInputState>>;
  };
  // A lost Save receipt can outlive the bounded admission search. Keep
  // its identity independent of whichever run the reader joins next.
  const [lostSetup, setLostSetup] = useState<RunWatch>();
  const [chatFinishes, setChatFinishes] = useState<RunWatch[]>([]);
  // After the fast search ends, release the composer but keep looking
  // for the pending Save while this page remains in the foreground.
  const trackingSetup =
    lostSetup?.source === "status" && lostSetup.thread_id === onStreamThreadId;
  const pollInterval = statusInterval || (trackingSetup ? 30_000 : false);
  const runsQuery = useThreadRuns(onStreamThreadId ?? undefined, {
    enabled: !isMock,
    refetchInterval: pollInterval,
  });
  const [watch, setWatch] = useState<RunWatch>();
  const watchRef = useRef<RunWatch | undefined>(undefined);
  const approvalReaders = useRef<RunWatch[]>([]);
  const observingApproval =
    !!watch?.continuation?.approvalTools ||
    chatFinishes.some((run) => run.continuation?.approvalTools);
  useEffect(() => {
    approvalReaders.current = watch ? [...chatFinishes, watch] : chatFinishes;
  }, [chatFinishes, watch]);
  // Keep queued events when a live reader becomes a pending notification.
  useEffect(() => {
    if (!observingApproval || !onStreamThreadId) return;
    const name = approvalChannel(runInputAccount, onStreamThreadId);
    const markNext = (data: unknown) => {
      if (!Array.isArray(data) || !data.length || !data.every(isNonEmptyString))
        return;
      for (const run of approvalReaders.current) {
        const boundary = run.continuation;
        if (
          run.thread_id === onStreamThreadId &&
          boundary?.approvalTools &&
          !boundary.pendingTools
        ) {
          boundary.pendingTools = new Set(data);
          boundary.onHandoff?.();
        }
      }
    };
    const local = (event: Event) => {
      if (event instanceof CustomEvent) markNext(event.detail);
    };
    window.addEventListener(name, local);
    const channel = openApprovalChannel(name);
    if (channel) channel.onmessage = (event) => markNext(event.data);
    return () => {
      window.removeEventListener(name, local);
      channel?.close();
    };
  }, [observingApproval, runInputAccount, onStreamThreadId]);
  const publish = useCallback((next?: RunWatch) => {
    watchRef.current = next;
    setWatch(next);
  }, []);
  const deliverFinish = useCallback((values: AgentThreadState) => {
    // The SDK invokes this in its stream try block. A page notification
    // failure must not turn a successful run into a stream error.
    try {
      listeners.current.onFinish?.(values);
    } catch (error) {
      console.error("Thread onFinish listener failed:", error);
    }
  }, []);
  // SDK failure and abort paths do not reliably release the tab's pointer.
  // Retire the ID and its reconnect permission together, whichever source
  // establishes completion or hands off to a successor first.
  const retireRun = useCallback((threadId: string, runId: string) => {
    completedRunIdsRef.current.add(runId);
    clearReconnectRun(threadId, runId);
  }, []);
  const observeRun = useCallback(
    (
      run: RunIdentity,
      source: RunWatch["source"] = "status",
      recoveredMessageId?: string,
    ) => {
      const previous = watchRef.current;
      const same =
        previous?.thread_id === run.thread_id &&
        previous.run_id === run.run_id &&
        (run.run_id !== null || !previous.submission);
      if (same && (source === "status" || previous.source === source)) return;
      // Only one turn is admitted per thread. Its predecessor cannot reclaim
      // ownership via late SDK callbacks, stale Inputs or an older runs list.
      if (!same && previous?.thread_id === run.thread_id && previous.run_id)
        retireRun(previous.thread_id, previous.run_id);
      // A list can include a terminal run before the SDK receives the
      // creation headers and writes its pointer for the first time.
      if (
        run.run_id &&
        (source === "finished" || completedRunIdsRef.current.has(run.run_id))
      )
        retireRun(run.thread_id, run.run_id);
      const next: RunWatch = {
        thread_id: run.thread_id,
        run_id: run.run_id,
        // A rejected POST keeps the old finish. A new metadata-less finish
        // needs a fresh identity even if the last run also had no ID.
        anonymousFinish: run.run_id === null ? Symbol() : undefined,
        source,
        // Approval resumes and prepared replays can be admitted without
        // a new human message. They still own a completion.
        continuation:
          source === "submitted"
            ? previous?.submission?.continuation
            : same
              ? previous.continuation
              : undefined,
        rejoined:
          source === "joined" ||
          source === "native" ||
          (same && previous.rejoined),
        submission:
          same && source !== "submitted" && source !== "joined"
            ? previous.submission
            : undefined,
        messageId: lostSetup
          ? undefined
          : source === "submitted"
            ? (previous?.submission?.messageId ?? recoveredMessageId)
            : same
              ? (previous.messageId ?? recoveredMessageId)
              : recoveredMessageId,
        deferredHead: same ? previous.deferredHead : undefined,
        deferredCheckpoint: same ? previous.deferredCheckpoint : undefined,
        live: same && previous.live ? previous.live : {},
        postedSteers: same ? previous.postedSteers : undefined,
        unavailable: source === "unavailable" || (same && previous.unavailable),
      };
      if (
        !isMock &&
        (source === "submitted" ||
          source === "finished" ||
          source === "missing")
      ) {
        // Invalidation alone reuses a pending first fetch when there is no
        // cached data. Fence both sources before the post-transition refresh.
        const key = ["thread", run.thread_id];
        const inputs = [...runInputsKey(run.thread_id), runInputAccount];
        void queryClient.cancelQueries({ queryKey: key, exact: true });
        void queryClient.cancelQueries({ queryKey: inputs, exact: true });
        next.priorRuns = queryClient.getQueryState(key)?.dataUpdateCount;
        next.priorInputs = queryClient.getQueryData(inputs);
        if (source === "submitted")
          void queryClient.invalidateQueries({ queryKey: inputs, exact: true });
      }
      if (run instanceof RunStreamUnavailable) {
        next.preflightStart = runStartMicros(run.created_at);
        const key = ["thread", run.thread_id];
        void queryClient.cancelQueries({ queryKey: key, exact: true });
        next.priorRuns = queryClient.getQueryState(key)?.dataUpdateCount;
        void queryClient.invalidateQueries({ queryKey: key, exact: true });
      }
      publish(next);
    },
    [isMock, lostSetup, publish, queryClient, retireRun, runInputAccount],
  );
  const resolvingThread = useRef<string | null>(null);
  const beginSubmission = useCallback(
    (
      id: string,
      messageId?: string,
      onAdmission?: SendMessageOptions["onAdmission"],
      approvalTools?: Set<string>,
    ) => {
      const previous = watchRef.current;
      // Upload or replay preparation can outlive the view or a new join.
      // Recheck before onSent, while the caller can still keep the draft.
      if (
        currentViewThreadIdRef.current !== currentViewThreadId ||
        resolvingThread.current === id ||
        (previous && previous.thread_id !== id) ||
        (previous && previous !== watch && previous.source !== "finished")
      )
        throw new Error(t.inputBox.runInputUnavailable);
      if (
        previous?.run_id &&
        previous.source !== "joined" &&
        previous.source !== "native"
      )
        clearReconnectRun(previous.thread_id, previous.run_id);
      publish({
        // Keep this thread's observation (including its source) until the
        // new POST has its own run ID.
        ...(previous ?? { thread_id: id, source: "status" }),
        // A subsequent rejection must not re-deliver a settled turn.
        messageId:
          previous?.source === "finished" ? undefined : previous?.messageId,
        submission: {
          phase: "posting",
          messageId,
          onAdmission,
          continuation: messageId
            ? undefined
            : {
                seen: new Set(
                  messagesRef.current.map((m) => m.id).filter(isNonEmptyString),
                ),
                humanId: approvalTools
                  ? lastHumanId(messagesRef.current)
                  : undefined,
                approvalTools,
              },
        },
      });
    },
    [currentViewThreadId, publish, t.inputBox.runInputUnavailable, watch],
  );
  const observedId =
    watch && watch.thread_id === onStreamThreadId ? watch.run_id : undefined;
  // The Gateway only lists the newest 100 runs. A slow detail read must
  // never hold up a fresh list (e.g. a successor after a reconnect 404).
  const detailId =
    !isMock &&
    observedId &&
    !completedRunIdsRef.current.has(observedId) &&
    (runsQuery.isError ||
      !runsQuery.data?.some((run) => run.run_id === observedId))
      ? observedId
      : undefined;
  const detail = useObservedRun(onStreamThreadId, detailId, statusInterval);
  const runs = useMemo(() => {
    const run = detail.data;
    return run
      ? [
          ...(runsQuery.data ?? []).filter((row) => row.run_id !== run.run_id),
          run,
        ]
      : runsQuery.data;
  }, [detail.data, runsQuery.data]);
  const listVersion =
    watch?.priorRuns === undefined
      ? undefined
      : queryClient.getQueryState(["thread", onStreamThreadId])
          ?.dataUpdateCount;
  const staleRuns =
    watch?.priorRuns !== undefined && watch.priorRuns === listVersion;
  const activeRun = runs?.find(
    (run) =>
      ACTIVE_RUN_STATUSES.has(run.status) &&
      !completedRunIdsRef.current.has(run.run_id) &&
      (!staleRuns || run.run_id === watch?.run_id),
  );
  const activeRunId = activeRun?.run_id;
  const endedRunIds = useMemo(
    () =>
      new Set(
        runs
          ?.filter((run) => TERMINAL_RUN_STATUSES.has(run.status))
          .map((run) => run.run_id),
      ),
    [runs],
  );
  const waitingForInputRunIds = useMemo(
    () =>
      new Set(
        (runs ?? [])
          .filter((run) => run.status === "waiting_for_input")
          .map((run) => run.run_id),
      ),
    [runs],
  );
  const activeRunRejoinRef = useRef<ActiveRunRejoinState>(
    createActiveRunRejoinState(),
  );
  const [activeRunRejoinRetry, setActiveRunRejoinRetry] = useState(0);
  // Keep listeners ref updated with latest callbacks
  useEffect(() => {
    listeners.current = { onSend, onStart, onFinish };
  }, [onSend, onStart, onFinish]);

  useEffect(() => {
    const normalizedThreadId = threadId ?? null;
    timedOutApprovalSubmissionRef.current = null;
    if (!normalizedThreadId) {
      // Reset when the UI moves back to a brand new unsaved thread.
      startedRef.current = false;
      setOnStreamThreadId(normalizedThreadId);
    } else {
      setOnStreamThreadId(normalizedThreadId);
    }
    if (threadIdRef.current !== normalizedThreadId) {
      setLostSetup(undefined);
      setChatFinishes([]);
      publish();
    }
    threadIdRef.current = normalizedThreadId;
    if (normalizedThreadId && !isMock && !watchRef.current) {
      const id = readReconnectRun(normalizedThreadId);
      if (id && !completedRunIdsRef.current.has(id)) {
        publish({
          thread_id: normalizedThreadId,
          run_id: id,
          source: "native",
          rejoined: true,
          live: {},
        });
      }
    }
  }, [isMock, publish, threadId]);
  useEffect(() => {
    return () => {
      timedOutApprovalSubmissionRef.current = null;
      settlePendingApproval(false);
    };
  }, [settlePendingApproval]);

  useEffect(() => {
    const timedOutApproval = timedOutApprovalSubmissionRef.current;
    if (!timedOutApproval || restInterruptsLoading || restInterruptsError) {
      return;
    }
    const stillPending = extractHitlApprovalRequests(restInterrupts).some(
      (request) => request.request_id === timedOutApproval.requestId,
    );
    if (!stillPending) {
      timedOutApprovalSubmissionRef.current = null;
    }
  }, [restInterrupts, restInterruptsError, restInterruptsLoading]);

  const handleStreamStart = useCallback((_threadId: string, _runId: string) => {
    threadIdRef.current = _threadId;
    setOptimisticThreadId((currentOptimisticThreadId) => {
      const currentView = currentViewThreadIdRef.current;
      if (
        currentOptimisticThreadId &&
        (currentOptimisticThreadId === currentView ||
          currentOptimisticThreadId === _threadId)
      ) {
        return _threadId;
      }
      return currentOptimisticThreadId;
    });
    setLiveMessagesThreadId((currentLiveMessagesThreadId) => {
      const currentView = currentViewThreadIdRef.current;
      if (
        currentLiveMessagesThreadId &&
        (currentLiveMessagesThreadId === currentView ||
          currentLiveMessagesThreadId === _threadId)
      ) {
        return _threadId;
      }
      return currentLiveMessagesThreadId;
    });
    if (!startedRef.current) {
      listeners.current.onStart?.(_threadId, _runId);
      startedRef.current = true;
    }
    setOnStreamThreadId(_threadId);
  }, []);

  const { tasksRef, setTasks } = useSubtaskContext();
  const updateSubtask = useUpdateSubtask();

  const scheduleActiveRunRejoinRetry = useCallback(
    (run: Pick<Run, "thread_id" | "run_id"> | undefined) => {
      const rejoin = activeRunRejoinRef.current;
      // SDK 1.6.0 LGP joinStream errors include { thread_id, run_id }; history
      // errors omit it. Re-verify this callback contract when upgrading the SDK.
      if (
        run &&
        !rejoin.inFlight &&
        watchRef.current?.source !== "submitted" &&
        readReconnectRun(run.thread_id) === run.run_id
      ) {
        // The SDK's same-tab reconnect tries once and keeps its pointer on
        // error, so the recovery effect would keep deferring to a stream that
        // no longer exists. Release the pointer and let recovery take over.
        clearReconnectRun(run.thread_id, run.run_id);
        setActiveRunRejoinRetry((current) => current + 1);
        return;
      }
      if (
        !rejoin.inFlight ||
        !rejoin.threadId ||
        !rejoin.runId ||
        run?.thread_id !== rejoin.threadId ||
        run?.run_id !== rejoin.runId
      ) {
        return;
      }

      rejoin.inFlight = false;
      clearReconnectRun(rejoin.threadId, rejoin.runId);
      const retryDelay = ACTIVE_RUN_REJOIN_RETRY_DELAYS_MS[rejoin.attempts - 1];
      if (retryDelay === undefined) {
        return;
      }

      rejoin.retryTimer = setTimeout(() => {
        rejoin.retryTimer = null;
        setActiveRunRejoinRetry((current) => current + 1);
      }, retryDelay);
    },
    [],
  );

  const settleActiveRunRejoin = useCallback(() => {
    const rejoin = activeRunRejoinRef.current;
    if (!rejoin.inFlight) {
      return;
    }
    rejoin.inFlight = false;
    rejoin.settled = true;
    if (rejoin.retryTimer !== null) {
      clearTimeout(rejoin.retryTimer);
      rejoin.retryTimer = null;
    }
  }, []);

  const clearPreparedReplayMasks = useCallback(
    (replay: PendingPreparedReplayMask | null) => {
      if (!replay) {
        return;
      }
      setPendingSupersededRunIds((current) =>
        removeSetItems(current, [replay.targetRunId]),
      );
      setPendingSupersededMessageIds((current) =>
        removeSetItems(current, replay.supersededMessageIds),
      );
      if (pendingPreparedReplayRef.current === replay) {
        pendingPreparedReplayRef.current = null;
      }
    },
    [],
  );

  // Abort in-flight SSE connections on unmount without cancelling the server run
  // (the SDK's useStream leaves joinStream sockets open on unmount, which exhausts
  // the browser's 6-connection HTTP/1.1 pool when side panels open and close).
  const unmountAbortRef = useRef<AbortController | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    unmountAbortRef.current = controller;
    // Queued SDK work must also see the abort after cleanup.
    return () => controller.abort();
  }, []);
  const liveInterruptSnapshotSeqRef = useRef<{
    threadId: string | null;
    seq: number;
  }>({ threadId: onStreamThreadId ?? null, seq: 0 });
  if (
    liveInterruptSnapshotSeqRef.current.threadId !== (onStreamThreadId ?? null)
  ) {
    liveInterruptSnapshotSeqRef.current = {
      threadId: onStreamThreadId ?? null,
      seq: 0,
    };
  }
  const recordLiveInterruptSeq = useCallback(
    (targetThreadId: string, seq: number) => {
      if (liveInterruptSnapshotSeqRef.current.threadId === targetThreadId) {
        liveInterruptSnapshotSeqRef.current.seq = Math.max(
          liveInterruptSnapshotSeqRef.current.seq,
          seq,
        );
      } else {
        liveInterruptSnapshotSeqRef.current = {
          threadId: targetThreadId,
          seq,
        };
      }
    },
    [],
  );
  const baseClient = useMemo(
    () => getAPIClient(isMock, completedRunIdsRef.current),
    [isMock],
  );
  const streamClient = useMemo(
    () =>
      withUnmountAbortClient(baseClient, () => unmountAbortRef.current?.signal),
    [baseClient],
  );

  const thread = useStream<AgentThreadState>({
    client: streamClient,
    assistantId,
    threadId: onStreamThreadId,
    // The SDK reads the mount key again on Stop and removes it on every
    // successful stream. Another reader may have replaced it in the meantime.
    reconnectOnMount: () => ({
      getItem(key) {
        const id = key.slice("lg:stream:".length);
        const current = watchRef.current;
        const pointer = readReconnectRun(id);
        if (current?.thread_id !== id) return pointer;
        return current.submission?.phase !== "posting" &&
          current.run_id === pointer &&
          current.source !== "status" &&
          current.source !== "finished"
          ? pointer
          : null;
      },
      setItem(key, runId) {
        rememberReconnectRun(key.slice("lg:stream:".length), runId);
      },
      removeItem(key) {
        const current = watchRef.current;
        if (
          current?.run_id &&
          key === `lg:stream:${current.thread_id}` &&
          current.submission?.phase !== "posting" &&
          current.source !== "status"
        )
          clearReconnectRun(current.thread_id, current.run_id);
      },
    }),
    fetchStateHistory: { limit: 1 },
    // Batch stream updates received in the same macrotask without adding a
    // fixed debounce interval that could delay a continuously active stream.
    // Coalesce same-tick stream events into one React notification. Only the
    // boolean tier is safe: the SDK's numeric tier is a trailing debounce that
    // starves UI updates while chunks keep arriving faster than the window.
    // Keep explicit: SDK types claim @default true, but runtime uses throttle ?? false.
    throttle: true,
    onStop() {
      // StreamManager swallows AbortError without calling onError. Stop is
      // synchronous, so release only the request that has not acquired an ID.
      const current = watchRef.current;
      if (current?.submission?.phase === "posting")
        publish({ ...current, submission: undefined });
    },
    onCreated(meta) {
      if (
        currentViewThreadIdRef.current !== currentViewThreadId &&
        threadIdRef.current !== meta.thread_id
      )
        return;
      recordLiveInterruptSeq(meta.thread_id, nextThreadInterruptSeq());
      const pendingApproval = pendingApprovalSubmissionRef.current;
      const timedOutApproval = timedOutApprovalSubmissionRef.current;
      const acceptedRequestId =
        pendingApproval?.threadId === meta.thread_id
          ? pendingApproval.requestId
          : timedOutApproval?.threadId === meta.thread_id
            ? timedOutApproval.requestId
            : null;
      if (pendingApproval?.threadId === meta.thread_id) {
        settlePendingApproval(true);
      }
      if (acceptedRequestId) {
        timedOutApprovalSubmissionRef.current = null;
        setAnsweredApprovalState((current) => {
          const requestIds = new Set(
            current.threadId === meta.thread_id ? current.requestIds : [],
          );
          requestIds.add(acceptedRequestId);
          for (const id of pendingApproval?.requestIds ?? [])
            requestIds.add(id);
          return { threadId: meta.thread_id, requestIds };
        });
      }
      const pending = watchRef.current;
      if (
        pending?.thread_id === meta.thread_id &&
        pending.submission?.phase === "posting"
      )
        pending.submission.onAdmission?.(true);
      const approved = pending?.submission?.continuation?.approvalTools;
      if (
        acceptedRequestId &&
        approved &&
        pending.thread_id === meta.thread_id
      ) {
        const name = approvalChannel(runInputAccount, meta.thread_id);
        const ids = [...approved];
        window.dispatchEvent(new CustomEvent(name, { detail: ids }));
        const channel = openApprovalChannel(name);
        try {
          channel?.postMessage(ids);
        } catch {
          // Cross-tab notification must never interfere with admission.
        } finally {
          channel?.close();
        }
      }
      observeRun(meta, "submitted");
      handleStreamStart(meta.thread_id, meta.run_id);
      if (!hiddenFromThreadLists) {
        const now = new Date().toISOString();
        const snapshot: AgentThread = {
          thread_id: meta.thread_id,
          created_at: now,
          updated_at: now,
          metadata: context.agent_name
            ? { agent_name: context.agent_name }
            : {},
          status: "busy",
          values: {
            title: t.pages.newChat,
            messages: [],
            artifacts: [],
          },
          interrupts: {},
        };
        upsertThreadInSearchCache(queryClient, snapshot);
        upsertThreadInInfiniteCache(queryClient, snapshot);
      }
      if (context.agent_name && !isMock) {
        void getAPIClient()
          .threads.update(meta.thread_id, {
            metadata: { agent_name: context.agent_name },
          })
          .catch(() => ({}));
      }
    },
    onUpdateEvent(data, { mutate }) {
      const eventThreadId = threadIdRef.current;
      if (eventThreadId) {
        recordLiveInterruptSeq(eventThreadId, nextThreadInterruptSeq());
      }
      if (hasRenderedThreadStateUpdate(data)) {
        mutate((previous) => reduceThreadStateUpdates(previous, data) ?? {});
      }

      const _messages = getSummarizationMiddlewareMessages(data);
      if (_messages && _messages.length >= 2) {
        for (const m of _messages) {
          // Backward-compat shim: pre-PR2 threads may still carry a synthetic
          // HumanMessage(name="summary") from the old summarization path. New
          // threads keep the summary in ThreadState.summary_text instead.
          if (m.name === "summary" && m.type === "human") {
            summarizedRef.current?.add(m.id ?? "");
          }
        }
        const transientMessages = computeSummarizationTransientMessages(
          messagesRef.current,
          _messages,
          summarizedRef.current ?? new Set<string>(),
          renderedMessageSnapshotRef.current.threadId === threadIdRef.current
            ? renderedMessageSnapshotRef.current.messages
            : EMPTY_MESSAGES,
        );
        transientHistoryOrderRef.current = mergeTransientHistoryBridgeOrder(
          transientHistoryOrderRef.current,
          transientMessages,
        );
        transientHistoryBridgeRef.current = mergeTransientHistoryBridge(
          transientHistoryBridgeRef.current,
          transientMessages,
        );
        transientHistoryThreadIdRef.current = threadIdRef.current;
        messagesRef.current = [];
      }

      const updates: Array<Partial<AgentThreadState> | null> = Object.values(
        data || {},
      );
      for (const update of updates) {
        if (update && "title" in update && update.title) {
          const currentThreadId = threadIdRef.current;
          if (currentThreadId) {
            setThreadTitleInCaches(queryClient, currentThreadId, update.title);
          }
        }
      }
    },
    onCustomEvent(event: unknown, context) {
      // The SDK refreshes history after EOF. Preserve the admitted stream's
      // final values before an older checkpoint can replace them.
      if (
        event instanceof ReaderSnapshot ||
        event instanceof RunStreamUnavailable ||
        event instanceof RunStreamEnded
      ) {
        const active = watchRef.current;
        if (
          (active?.continuation?.approvalTools ||
            active?.messageId ||
            active?.rejoined) &&
          active.thread_id === event.thread_id &&
          active.run_id === event.run_id &&
          active.live
        ) {
          if (event instanceof ReaderSnapshot && event.proof)
            active.live.proof = event.proof;
          let liveHead: AgentThreadState | undefined;
          context?.mutate((values) => {
            if (values.messages?.length) liveHead = values;
            return {};
          });
          if (liveHead) {
            active.live.current = advanceReader(
              replyPosition(queryClient, event.thread_id, event.run_id),
              event.run_id,
              active.live.current,
              liveHead,
              active.messageId,
              active.postedSteers,
              queryClient.getQueryData<RunWatch["priorInputs"]>([
                ...runInputsKey(event.thread_id),
                runInputAccount,
              ])?.items,
            );
          }
        }
      }
      if (event instanceof ReaderSnapshot) return;
      // SDK onFinish requires a history head. The Gateway end event or
      // terminal preflight is sufficient even if history is delayed or fails.
      if (event instanceof RunStreamEnded) {
        if (
          !isMock &&
          event.thread_id === threadIdRef.current &&
          !completedRunIdsRef.current.has(event.run_id)
        ) {
          observeRun(event, "finished");
          settleActiveRunRejoin();
          invalidateStoppedThreadCaches(queryClient, event.thread_id);
        }
        return;
      }
      if (event instanceof RunStreamUnavailable) {
        if (
          !isMock &&
          event.thread_id === threadIdRef.current &&
          !completedRunIdsRef.current.has(event.run_id)
        ) {
          observeRun(event, "unavailable");
          settleActiveRunRejoin();
        }
        return;
      }
      // Narrow `event.type` once; taskEventToSubtaskUpdate already validated the
      // task_* events, so the per-branch re-narrowing below reads this single
      // source of truth instead of re-checking the object shape each time.
      const eventType =
        typeof event === "object" && event !== null && "type" in event
          ? (event as { type: unknown }).type
          : undefined;

      if (eventType === "stream_replay_gap") {
        setOptimisticMessages([]);
        setOptimisticThreadId(null);
        setLiveMessagesThreadId(null);
        setPendingSupersededRunIds(new Set());
        setPendingSupersededMessageIds(new Set());
        messagesRef.current = [];
        transientHistoryBridgeRef.current = [];
        transientHistoryOrderRef.current = [];
        transientHistoryThreadIdRef.current = null;
        summarizedRef.current = new Set<string>();
        localTurnAnchorRef.current = null;
        tasksRef.current = {};
        setTasks({});
        invalidateStoppedThreadCaches(queryClient, threadIdRef.current, isMock);
        if (threadIdRef.current && !isMock) {
          void queryClient.invalidateQueries({
            queryKey: threadTokenUsageQueryKey(threadIdRef.current),
          });
        }
        toast.warning(t.conversation.streamReplayGap);
        return;
      }

      const taskUpdate = taskEventToSubtaskUpdate(event);
      if (taskUpdate) {
        updateSubtask(taskUpdate);
      }

      if (eventType === "task_running") {
        const e = event as {
          type: "task_running";
          task_id: string;
          message: AIMessage;
          message_index?: number;
        };
        // Accumulate the full step history instead of overwriting (#3779): keep
        // latestMessage for the collapsed-header tool-call hint, and append the
        // normalized step (assistant turn or tool output) to the timeline.
        updateSubtask({
          id: e.task_id,
          latestMessage: e.message,
          steps: [messageToStep(e.message, e.message_index ?? 0)],
        });
        return;
      }

      if (eventType === "llm_retry" || eventType === "llm_model_fallback") {
        const e = event as { type: string; message?: unknown };
        if (typeof e.message === "string" && e.message.trim()) {
          toast(e.message);
        }
      }
    },
    onError(error, run) {
      if (
        unmountAbortRef.current?.signal.aborted ||
        error instanceof StreamHistoryTimeout
      )
        return;
      if (!run && currentViewThreadIdRef.current !== currentViewThreadId)
        return;
      const recovery = activeRunRejoinRef.current;
      if (
        run &&
        recovery.inFlight &&
        recovery.runId !== run.run_id &&
        watchRef.current?.run_id !== run.run_id
      )
        return;
      const confirmed = run && completedRunIdsRef.current.has(run.run_id);
      if (
        run &&
        (run.thread_id !== threadIdRef.current ||
          (confirmed && watchRef.current?.run_id !== run.run_id))
      )
        return;
      timedOutApprovalSubmissionRef.current = null;
      if (pendingApprovalSubmissionRef.current) {
        settlePendingApproval(false);
      }
      const erroredThreadId = run?.thread_id ?? threadIdRef.current;
      // Acceptance does not prove the replay completed. Reopen only requests
      // still advertised as pending; completed historical answers stay hidden.
      const stillPendingRequestIds = new Set(
        extractHitlApprovalRequests([
          ...extractHitlApprovalRequests(liveInterruptRef.current),
          ...extractHitlApprovalRequests(restInterruptsRef.current),
        ]).map((request) => request.request_id),
      );
      setAnsweredApprovalState((current) => {
        if (current.threadId !== erroredThreadId) {
          return current;
        }
        const requestIds = new Set(
          [...current.requestIds].filter(
            (requestId) => !stillPendingRequestIds.has(requestId),
          ),
        );
        return requestIds.size === current.requestIds.size
          ? current
          : { threadId: current.threadId, requestIds };
      });
      if (!confirmed) scheduleActiveRunRejoinRetry(run);
      setOptimisticMessages([]);
      setOptimisticThreadId(null);
      setLiveMessagesThreadId(null);
      pendingPreparedReplayRef.current = null;
      setPendingSupersededRunIds(new Set());
      setPendingSupersededMessageIds(new Set());
      toast.error(getStreamErrorToastMessage(error, t, true));
      const submitted = watchRef.current;
      const status = getHttpStatus(error);
      const uncertain =
        !run &&
        submitted?.submission?.phase === "posting" &&
        !!submitted.submission.messageId &&
        (!status || status >= 500);
      if (
        !run &&
        submitted?.submission?.phase === "posting" &&
        status &&
        status >= 400 &&
        status < 500
      ) {
        submitted.submission.onAdmission?.(false);
      }
      // Bootstrap has no route ID. After a lost creation response, use
      // the submitted thread solely to look up the exact human message.
      if (bootstrap && !isMock && !threadIdRef.current && uncertain) {
        threadIdRef.current = submitted.thread_id;
        setOnStreamThreadId(submitted.thread_id);
      }
      if (threadIdRef.current && !isMock) {
        if (!run && submitted?.submission?.phase === "posting") {
          const { messageId } = submitted.submission;
          publish({
            ...submitted,
            submission: uncertain
              ? { phase: "uncertain", messageId }
              : undefined,
          });
          if (uncertain) {
            if (bootstrap && submitted.submission.onAdmission) {
              setLostSetup({
                thread_id: submitted.thread_id,
                messageId,
                source: "status",
                unavailable: true,
              });
            }
            // A lost POST response can hide an admitted run. Discover it by
            // its exact human message ID without repeating the POST.

            const filters = {
              queryKey: ["thread", threadIdRef.current],
              exact: true,
            };
            void queryClient.cancelQueries(filters);
            void queryClient.invalidateQueries(filters);
          }
        }
        if (!confirmed && run?.thread_id === threadIdRef.current) {
          const missing =
            getHttpStatus(error) === 404 &&
            watchRef.current?.source !== "submitted";
          observeRun(run, missing ? "missing" : "status");
          // A known unfollowed run already has a status poll. Resetting it
          // on every failed rejoin postpones detection of the actual end.
          if (missing || run.run_id !== knownActiveRunId) {
            const filters = {
              queryKey: ["thread", run.thread_id],
              exact: true,
            };
            void queryClient.cancelQueries(filters);
            void queryClient.invalidateQueries(filters);
          }
        }
        void queryClient.invalidateQueries({
          queryKey: runInputsKey(threadIdRef.current),
        });
        void queryClient.invalidateQueries({
          queryKey: threadHistoryQueryKey(threadIdRef.current),
        });
      }
    },
    onFinish(state, run) {
      if (unmountAbortRef.current?.signal.aborted) return;
      if (!run && currentViewThreadIdRef.current !== currentViewThreadId)
        return;
      const current = watchRef.current;
      if (
        run &&
        (run.thread_id !== threadIdRef.current ||
          (completedRunIdsRef.current.has(run.run_id) &&
            current?.run_id !== run.run_id))
      )
        return;
      const values = state.values;
      const deferredCheckpoint = historyCheckpoint(state);
      if (current?.unavailable && current.run_id === run?.run_id) {
        // A late SDK callback must not restart the terminal read.
        if (
          current.source !== "finished" &&
          (current.messageId || current.continuation) &&
          !current.submission
        ) {
          publish({ ...current, deferredHead: values, deferredCheckpoint });
        }
        return;
      }
      settlePendingApproval(false);
      const alreadyConfirmed =
        run &&
        current?.run_id === run.run_id &&
        completedRunIdsRef.current.has(run.run_id);
      if (!alreadyConfirmed && threadIdRef.current) {
        observeRun(
          run ?? { thread_id: threadIdRef.current, run_id: null },
          "finished",
        );
      }
      settleActiveRunRejoin();
      const owner = watchRef.current;
      if (owner?.messageId && owner.run_id === run?.run_id) {
        if (!owner.submission)
          publish({ ...owner, deferredHead: values, deferredCheckpoint });
      } else if (!bootstrap) {
        // Native reconnect can finish before the first status render
        // associates its run with a human input. Keep this head untrusted.
        if (
          (owner?.rejoined || owner?.continuation) &&
          owner.run_id === run?.run_id
        )
          publish({ ...owner, deferredHead: values, deferredCheckpoint });
        else deliverFinish(values);
      }
      pendingPreparedReplayRef.current = null;
      const finishedThreadId = threadIdRef.current;
      if (finishedThreadId) {
        recordLiveInterruptSeq(finishedThreadId, nextThreadInterruptSeq());
      }
      if (!alreadyConfirmed)
        invalidateStoppedThreadCaches(
          queryClient,
          run?.thread_id ?? finishedThreadId,
          isMock,
        );
    },
  });
  liveInterruptRef.current = thread.interrupt;

  const { isLoading: isThreadLoading, joinStream, stop: stopReader } = thread;
  // The active reader's detail query follows its own ID. If a successor
  // took over, a dropped Save row still needs confirmation by its exact ID.
  const setupDetail = useObservedRun(
    onStreamThreadId,
    trackingSetup && lostSetup.run_id && lostSetup.run_id !== observedId
      ? lostSetup.run_id
      : undefined,
    UNFOLLOWED_ACTIVE_RUN_POLL_MS,
  ).data;
  useEffect(() => {
    const id = lostSetup?.messageId;
    if (
      !id ||
      lostSetup.source === "finished" ||
      lostSetup.thread_id !== onStreamThreadId
    )
      return;
    const runId =
      lostSetup.run_id ??
      runs?.find((row) => includesSubmission(row, id))?.run_id;
    if (!runId) return;
    const terminal =
      endedRunIds.has(runId) ||
      (setupDetail?.run_id === runId &&
        TERMINAL_RUN_STATUSES.has(setupDetail.status)) ||
      (watch?.run_id === runId && watch.source === "finished");
    // A terminal detail can arrive without any matching list row.
    // Retire it before a stale list can offer it for rejoin.
    if (terminal) retireRun(lostSetup.thread_id, runId);
    if (terminal || !lostSetup.run_id)
      setLostSetup({
        ...lostSetup,
        run_id: runId,
        source: terminal ? "finished" : "status",
      });
  }, [
    endedRunIds,
    lostSetup,
    onStreamThreadId,
    retireRun,
    runs,
    setupDetail,
    watch,
  ]);
  // An admitted follow-up may start before the previous checkpoint is
  // readable. Keep confirmed chat notifications in order, without tying
  // their lifetime to the active reader or delaying the next send.
  const readerDone = watch?.unavailable === true || !isThreadLoading;
  useEffect(() => {
    if (
      bootstrap ||
      !readerDone ||
      (!watch?.messageId && !watch?.rejoined && !watch?.continuation) ||
      watch.source !== "finished" ||
      watch.submission ||
      watchRef.current !== watch ||
      !listeners.current.onFinish
    )
      return;
    publish({
      ...watch,
      messageId: undefined,
      rejoined: false,
      continuation: undefined,
      live: undefined,
      postedSteers: undefined,
      deferredHead: undefined,
      deferredCheckpoint: undefined,
    });
    setChatFinishes((pending) => [...pending, watch]);
  }, [bootstrap, publish, readerDone, watch]);
  const receipt = bootstrap ? (lostSetup ?? watch) : chatFinishes[0];
  // Both a local POST and an external join can acquire their identity after
  // the previous finish was queued. Use the next reader or queued receipt.
  // Reading it at delivery time must not cancel a pending checkpoint read.
  const nextHumanId = useRef<string | undefined>(undefined);
  // A detail query is released as soon as the run retires. Retain the
  // confirmed pause through the reader-to-notification handoff.
  const approvalRunId = receipt?.continuation?.approvalTools
    ? receipt.run_id
    : undefined;
  const approvalDetail = useObservedRun(
    onStreamThreadId,
    approvalRunId &&
      !runsQuery.data?.some((row) => row.run_id === approvalRunId)
      ? approvalRunId
      : undefined,
    false,
  );
  useEffect(() => {
    // Answering an approval changes its run to success and removes its
    // request metadata. Keep the pause on its own continuation, even
    // while an older notification is still at the front of the queue.
    for (const run of approvalReaders.current) {
      const boundary = run.continuation;
      if (!boundary?.approvalTools || !run.run_id) continue;
      const paused =
        runs?.find((row) => row.run_id === run.run_id) ??
        (approvalDetail.data?.run_id === run.run_id
          ? approvalDetail.data
          : undefined);
      if (paused?.status !== "waiting_for_input") continue;
      boundary.paused = true;
      const tools = extractHitlApprovalRequests(
        paused.metadata?.hitl_approval,
      ).flatMap((request) => request.pending_tool_call_ids);
      if (tools.length && !boundary.pendingTools) {
        boundary.pendingTools = new Set(tools);
        boundary.onHandoff?.();
      }
    }
    const nextReceipt = chatFinishes[1] ?? watch;
    nextHumanId.current =
      receipt?.continuation &&
      nextReceipt &&
      nextReceipt.run_id !== receipt.run_id
        ? (nextReceipt.messageId ??
          joinedMessageId(
            runs?.find((row) => row.run_id === nextReceipt.run_id),
          ))
        : undefined;
  }, [chatFinishes, watch, receipt, runs, approvalDetail.data]);
  const reconcileFinish = bootstrap
    ? !!lostSetup || readerDone
    : !approvalRunId || !approvalDetail.isFetching || !!approvalDetail.data;
  const lookupId =
    !bootstrap &&
    receipt?.rejoined &&
    !receipt.continuation &&
    !receipt.messageId
      ? receipt.run_id
      : undefined;
  const listedId = lookupId
    ? joinedMessageId(runs?.find((row) => row.run_id === lookupId))
    : undefined;
  const joinedDetail = useObservedRun(
    onStreamThreadId,
    lookupId && !listedId ? lookupId : undefined,
    false,
  );
  const messageId =
    receipt?.messageId ??
    listedId ??
    joinedMessageId(joinedDetail.data ?? undefined);
  // The SDK only calls onFinish for nonempty history. Status may also
  // retire a silent reader without an SDK callback. Reconcile once for the
  // admitted submission, independently of whether EOF supplied a checkpoint.
  useEffect(() => {
    const isCurrent = () =>
      !bootstrap || lostSetup
        ? threadIdRef.current === receipt?.thread_id
        : watchRef.current === receipt;
    if (
      !receipt ||
      (!messageId && !lookupId && !receipt.continuation) ||
      receipt.source !== "finished" ||
      receipt.submission ||
      !reconcileFinish ||
      !listeners.current.onFinish ||
      !isCurrent()
    )
      return;

    // The SDK can replace final stream values with a replica that has
    // not persisted an applied steer yet. An earlier answer in that same
    // run cannot complete the turn, even if its run ID matches.
    const inputKey = [...runInputsKey(receipt.thread_id), runInputAccount];
    const steering = () =>
      steerBoundary(
        receipt.run_id,
        receipt.live?.current,
        receipt.postedSteers,
        receipt.priorInputs?.items,
        queryClient.getQueryData<RunWatch["priorInputs"]>(inputKey)?.items,
      );
    const select = (values?: AgentThreadState, allowAnsweredPause = false) => {
      if (!values) return undefined;
      if (
        steering().inputs.some((input) =>
          precedesSteer(values, input, messageId),
        )
      )
        return undefined;
      if (receipt.continuation)
        return continuationHead(
          values,
          receipt.continuation,
          receipt.run_id,
          nextHumanId.current,
          allowAnsweredPause,
        );
      return messageId
        ? submissionHead(values, messageId, receipt.run_id)
        : values;
    };
    const liveHead = select(receipt.live?.current);
    const boundary = receipt.continuation;
    // Evaluate the old run's own idle checkpoint. The next admission can
    // replace the history head before the SDK's first read, and compaction
    // may already have dropped the preceding turn.
    const forRun = (
      values?: AgentThreadState,
      checkpoint?: ReturnType<typeof historyCheckpoint>,
    ) => {
      const original = {
        values,
        checkpoint: checkpoint?.idle ? checkpoint : undefined,
      };
      const proof = receipt.live?.proof;
      const runId = receipt.run_id;
      if (
        !proof?.terminal ||
        !runId ||
        bootstrap ||
        boundary?.paused ||
        checkpoint?.id === proof.checkpoint
      )
        return original;
      const { reply, time } = proof.terminal;
      const { inputs } = steering();
      if (
        !confirmsReply(proof, proof.checkpoint, reply.id, inputs) ||
        (checkpoint?.time != null && checkpoint.time < time)
      )
        return original;

      let answer = getMessageRunId(reply) === runId ? reply : undefined;
      if (values?.messages?.length) {
        // Never discard a competing version of the same turn. Either its
        // exact reply precedes a different prompt, or only later runs remain.
        const messages = completionMessages(values, runId);
        const index = messages.findIndex(
          (m) => m.id === reply.id && getMessageRunId(m) === runId,
        );
        // Only /history may carry the exact run ID of a legacy AI.
        const attributed = messages[index];
        if (attributed?.type === "ai") answer = attributed;
        // Web prompts need not have a run ID. Compaction can also drop
        // the preceding reply. Compare the actual surviving identities
        // and the checkpoint chronology before accepting a distinct turn.
        const tail = messages.slice(index + 1);
        if (tail.some((m) => taskRunId(m) === runId)) return original;
        const later = checkpoint?.time != null && checkpoint.time > time;
        const successor = tail.some((m) => {
          if (m.type === "human") {
            if (messageId && matchesSubmission(m, messageId)) return false;
            return index >= 0 || !!taskRunId(m) || (later && !!m.id);
          }
          return later && m.type === "ai" && !!getMessageRunId(m);
        });
        if (!successor) return original;
      }
      if (!answer) return original;
      if (
        inputs.some((input) => {
          const posted = runStartMicros(input.created_at);
          return posted !== null && posted >= time;
        })
      )
        return { values, checkpoint: undefined };
      return {
        values: {
          ...proof.terminal.values,
          title:
            [
              proof.terminal.values.title,
              values?.title,
              receipt.live?.current?.title,
            ].find(isNonEmptyString) ?? "",
          messages: [answer],
        },
        checkpoint: { id: proof.checkpoint, idle: true, time },
      };
    };
    const history = receipt.deferredHead
      ? forRun(receipt.deferredHead, receipt.deferredCheckpoint)
      : { values: undefined, checkpoint: undefined };
    const historyHead = select(history.values);
    const ownsRun = (head: AgentThreadState) =>
      !!receipt.run_id &&
      head.messages.some(
        (m) => m.type === "ai" && getMessageRunId(m) === receipt.run_id,
      );
    const ownsTool = (head: AgentThreadState) =>
      !!boundary && head.messages.some((m) => isApprovalResult(m, boundary));
    const complete = (
      head?: AgentThreadState,
      checkpoint?: AgentThreadState,
    ) => {
      if (!head) return false;
      if (bootstrap) return hasToolResult(head.messages, "setup_agent");
      if (!boundary) {
        const last = head.messages.at(-1);
        return (
          !!last &&
          last.type === "ai" &&
          !isHiddenFromUIMessage(last) &&
          !hasToolCalls(last) &&
          extractContentFromMessage(last).length > 0
        );
      }
      if (head.messages.at(-1)?.type !== "ai") return false;
      return (
        !boundary.approvalTools ||
        !!boundary.humanId ||
        ownsRun(head) ||
        head === liveHead ||
        ownsTool(head) ||
        !!checkpoint?.messages.some(
          (m) =>
            nextHumanId.current && matchesSubmission(m, nextHumanId.current),
        ) ||
        (!receipt.unavailable &&
          head === historyHead &&
          head.messages.length === 1)
      );
    };
    // Compare the entire interval, including intermediate tool calls. A
    // shorter prefix or a disjoint weaker checkpoint cannot replace it.
    const prefer = (known?: AgentThreadState, candidate?: AgentThreadState) => {
      if (!boundary || !known || !complete(known)) return candidate;
      if (!candidate) return known;
      const contains = (a: AgentThreadState, b: AgentThreadState) => {
        const id = b.messages.at(-1)?.id;
        return id && a.messages.some((m) => m.id === id);
      };
      if (contains(candidate, known)) {
        // A confirmed pause ends at the request. A later result for that
        // request belongs to another approval, even under the same human.
        const pause = known.messages.at(-1);
        if (
          boundary.paused &&
          pause?.type === "ai" &&
          (ownsRun(known) || ownsTool(known))
        ) {
          const index = candidate.messages.findIndex((m) => m.id === pause.id);
          const calls = getToolCalls(pause);
          if (
            candidate.messages
              .slice(index + 1)
              .some(
                (m) =>
                  m.type === "tool" &&
                  calls.some((call) => call.id === m.tool_call_id),
              )
          )
            return known;
        }
        return candidate;
      }
      if (contains(known, candidate)) return known;
      if (ownsRun(known) !== ownsRun(candidate))
        return ownsRun(known) ? known : candidate;
      if (known === liveHead || (ownsTool(known) && !ownsTool(candidate)))
        return known;
      return candidate;
    };
    // A waiting row need not be the submitted approval's parent. A
    // second approval can inherit the original human run.
    const priorHumans = new Set<string>();
    const unverifiedRecovery = (
      head: AgentThreadState | undefined,
      checkpoint: AgentThreadState | undefined,
      readsRemaining: number,
    ) => {
      if (
        !boundary?.approvalTools ||
        boundary.humanId ||
        boundary.paused ||
        historyHead ||
        liveHead ||
        !checkpoint ||
        (head && ownsRun(head))
      )
        return false;
      // Multiple disjoint old turns can arrive even on the last read.
      // Require a new turn extending a previously seen one before using
      // a matching provider slot without any other attribution.
      const humans = checkpoint.messages.filter((m) => m.type === "human");
      const current = humans.at(-1)?.id;
      const advances =
        !!current &&
        !priorHumans.has(current) &&
        humans.some((m) => m.id && priorHumans.has(m.id));
      for (const human of humans) if (human.id) priorHumans.add(human.id);
      return !!head && ownsTool(head) && (readsRemaining > 0 || !advances);
    };
    // A single matching idle history entry suffices, whether the SDK
    // or our explicit read saw it. A later request may see a successor.
    const orderOf = (
      raw?: AgentThreadState,
      head?: AgentThreadState,
      checkpoint?: ReturnType<typeof historyCheckpoint>,
    ) => {
      if (
        bootstrap ||
        boundary?.paused ||
        !complete(liveHead) ||
        !complete(head)
      )
        return;
      const { inputs } = steering();
      const order = compareRunReplies(
        receipt.run_id,
        receipt.live?.current,
        raw,
        inputs,
        replyPosition(queryClient, receipt.thread_id, receipt.run_id),
        liveHead?.messages.at(-1),
        head?.messages.at(-1),
      );
      if (
        order === "unresolved" &&
        checkpoint &&
        inputs.every((input) => {
          const posted = runStartMicros(input.created_at);
          return (
            posted === null ||
            (checkpoint.time !== null && checkpoint.time > posted)
          );
        }) &&
        confirmsReply(
          receipt.live?.proof,
          checkpoint.id,
          head?.messages.at(-1)?.id,
          inputs,
        )
      )
        return "newer";
      return order;
    };
    const initialOrder = orderOf(
      history.values,
      historyHead,
      history.checkpoint,
    );
    const latestSubmission = () => {
      if (initialOrder === "newer") return historyHead;
      if (initialOrder === "older" || initialOrder === "unresolved")
        return liveHead;
      if (bootstrap || boundary || !complete(liveHead))
        return prefer(liveHead, historyHead);
      const liveId = liveHead?.messages.at(-1)?.id;
      if (
        liveId &&
        receipt.deferredHead?.messages?.some((m) => m.id === liveId)
      )
        return historyHead;
      const previousId = historyHead?.messages.at(-1)?.id;
      if (
        !complete(historyHead) ||
        (previousId && liveHead?.messages.some((m) => m.id === previousId))
      )
        return liveHead;
      return historyHead;
    };
    const deferredHead = latestSubmission();
    // A timed out or empty history cannot erase a fully attributed idle
    // recovery. A contrary history or reliable sequence still takes priority.
    const recovered = forRun();
    const savedHead = select(recovered.values);
    const savedOrder = orderOf(
      recovered.values,
      savedHead,
      recovered.checkpoint,
    );
    let observedHistory = !!receipt.deferredHead?.messages?.length;
    const recoveredFallback = () =>
      !observedHistory &&
      complete(savedHead) &&
      (!complete(deferredHead) || savedOrder === "newer")
        ? savedHead
        : undefined;
    const deliver = (head?: AgentThreadState) => {
      if (!bootstrap) setChatFinishes((pending) => pending.slice(1));
      else if (lostSetup) setLostSetup(undefined);
      else
        publish({ ...receipt, messageId: undefined, deferredHead: undefined });
      const fallback =
        !bootstrap && !complete(deferredHead) ? undefined : deferredHead;
      deliverFinish(head ?? fallback ?? EMPTY_THREAD_VALUES);
    };
    if (!messageId && !receipt.continuation) {
      // Missing identity cannot authorize showing some other turn's text.
      // Allow the post-finish status refresh to supply it before notifying.
      const fallback = () =>
        deliver({ ...(deferredHead ?? EMPTY_THREAD_VALUES), messages: [] });
      if (deferredHead?.messages.length === 0) {
        fallback();
        return;
      }
      const timer = setTimeout(() => {
        if (isCurrent()) fallback();
      }, 3000);
      return () => clearTimeout(timer);
    }
    if (
      !receipt.unavailable &&
      initialOrder !== "unresolved" &&
      complete(deferredHead)
    ) {
      deliver(recoveredFallback() ?? deferredHead);
      return;
    }

    const controller = new AbortController();
    const { signal } = controller;
    let retry: ReturnType<typeof setTimeout> | undefined;
    const finish = (head?: AgentThreadState) => {
      if (signal.aborted || !isCurrent()) return;
      clearTimeout(deadline);
      clearTimeout(retry);
      controller.abort();
      deliver(head);
    };
    // The history response can beat a second tab's admission event.
    // Revisit the same checkpoint on handoff without another network read.
    let pendingCheckpoint: AgentThreadState | undefined;
    const resolvePause = (expired: boolean) => {
      if (!boundary?.paused) return undefined;
      const resolved = prefer(
        select(receipt.live?.current, expired),
        select(receipt.deferredHead, expired),
      );
      return prefer(resolved, select(pendingCheckpoint, expired));
    };
    if (boundary?.approvalTools) {
      boundary.onHandoff = () => {
        const resolved = resolvePause(false);
        if (complete(resolved)) finish(resolved);
      };
    }
    const deadline = setTimeout(
      () => finish(resolvePause(true) ?? recoveredFallback()),
      POLLING_READ_TIMEOUT_MS,
    );
    // A pending input polls every five seconds after EOF. Allow the
    // following history read to see application or cancellation. Unanchored
    // resumes likewise need an extra chance to establish ownership.
    let retries =
      steering().pending ||
      (receipt.continuation &&
        !receipt.continuation.humanId &&
        !complete(deferredHead))
        ? 2
        : 1;
    const read = async () => {
      let checkpoint: AgentThreadState | undefined;
      let idle: ReturnType<typeof historyCheckpoint>;
      try {
        const [latest] =
          await getAPIClient().threads.getHistory<AgentThreadState>(
            receipt.thread_id,
            { limit: 1, signal },
          );
        if (latest?.values?.messages?.length) observedHistory = true;
        const projected = latest?.values?.messages?.length
          ? forRun(latest.values, historyCheckpoint(latest))
          : { values: latest?.values, checkpoint: undefined };
        checkpoint = projected.values;
        idle = projected.checkpoint;
      } catch {
        // A failed read and an incomplete checkpoint share the same budget.
      }
      if (signal.aborted || !isCurrent()) return;
      if (checkpoint) pendingCheckpoint = checkpoint;
      let head = select(checkpoint);
      if (unverifiedRecovery(head, checkpoint, retries)) head = undefined;
      if (complete(head, checkpoint)) {
        const order = orderOf(checkpoint, head, idle);
        if (order === "older") head = liveHead;
        else if (order === "unresolved") {
          // A bare snapshot or a write preceding the input cannot settle
          // this conflict. Require an idle, post-input history head read
          // after completion, independently of the SDK finish callback.
          const { inputs } = steering();
          const finishedAt = idle?.time ?? null;
          const checkpointId = idle?.id;
          const posted = inputs.map((input) =>
            runStartMicros(input.created_at),
          );
          let settled = posted.every(
            (time) => time !== null && finishedAt !== null && finishedAt > time,
          );
          if (posted.includes(null) && isNonEmptyString(checkpointId)) {
            settled = await confirmCheckpointInputs(
              receipt.thread_id,
              checkpointId,
              head?.messages.at(-1)?.id,
              inputs,
              signal,
            );
            if (signal.aborted || !isCurrent()) return;
          }
          if (!settled) head = undefined;
        } else if (order !== "newer") head = prefer(deferredHead, head);
      }
      if (!complete(head, checkpoint)) {
        if (retries-- > 0) {
          retry = setTimeout(() => void read(), 3000);
          return;
        }
        // Keep listening for the handoff within the original deadline.
        if (
          !complete(deferredHead) &&
          boundary?.paused &&
          !boundary.pendingTools &&
          resolvePause(true)
        )
          return;
        // A partial read cannot override a complete result of this turn.
        head =
          recoveredFallback() ??
          (complete(deferredHead) ? deferredHead : undefined);
        if (!head && !bootstrap) head = EMPTY_THREAD_VALUES;
      }
      finish(head);
    };
    void read();
    return () => {
      if (boundary) boundary.onHandoff = undefined;
      controller.abort();
      clearTimeout(deadline);
      clearTimeout(retry);
    };
  }, [
    bootstrap,
    deliverFinish,
    lookupId,
    lostSetup,
    messageId,
    publish,
    queryClient,
    receipt,
    reconcileFinish,
    runInputAccount,
  ]);

  useEffect(() => {
    if (isMock || !onStreamThreadId || isThreadLoading) return;
    const receive = (id: string, runId: string) => {
      if (
        id !== onStreamThreadId ||
        id !== threadIdRef.current ||
        watchRef.current ||
        completedRunIdsRef.current.has(runId)
      )
        return;
      observeRun({ thread_id: id, run_id: runId }, "native");
      void joinStream(runId);
    };
    lateAdmissions.add(receive);
    return () => {
      lateAdmissions.delete(receive);
    };
  }, [isMock, isThreadLoading, joinStream, observeRun, onStreamThreadId]);
  useEffect(() => {
    // Switching project scope on /new can replace the displayed chat while
    // both SDK thread IDs are still unset. Release the old submission, but
    // keep the watch when the same chat acquires its SDK ID.
    if (onStreamThreadId || !currentViewThreadId) return;
    const current = watchRef.current;
    if (!current || current.thread_id === currentViewThreadId) return;
    publish();
    // With no SDK thread ID, Stop only aborts the local request.
    if (isThreadLoading && current.submission?.phase === "posting")
      void stopReader();
  }, [
    currentViewThreadId,
    isThreadLoading,
    onStreamThreadId,
    publish,
    stopReader,
  ]);

  const approvalFeature = useToolApprovalFeature(!!runInputAccount && !isMock);
  const liveApprovals = useQuery({
    queryKey: approvalsKey(onStreamThreadId ?? "", runInputAccount),
    queryFn: ({ signal }) => fetchToolApprovals(onStreamThreadId!, signal),
    enabled:
      !!approvalFeature.data?.enabled &&
      !!onStreamThreadId &&
      !!runInputAccount &&
      !isMock,
    refetchInterval: (query) =>
      isThreadLoading || activeRunId || query.state.data?.requests.length
        ? 1000
        : false,
    retry: false,
  });
  const inputCapability = useRunInputsEnabled(!!runInputAccount && !isMock);
  const inputQuery = useQuery({
    queryKey: [...runInputsKey(onStreamThreadId ?? ""), runInputAccount],
    queryFn: ({ signal }) => fetchRunInputState(onStreamThreadId!, signal),
    // An equal response after a terminal boundary is fresh evidence.
    structuralSharing: false,
    enabled:
      inputCapability && !isMock && !!onStreamThreadId && !!runInputAccount,
    refetchInterval: (q) =>
      isThreadLoading || activeRunId
        ? 1000
        : q.state.data?.items.some((x) =>
              ["pending", "applying", "dispatching"].includes(x.status),
            )
          ? 5000
          : false,
    retry: false,
  });
  const usageRunEnded =
    observedId === null ||
    (observedId !== undefined &&
      (completedRunIdsRef.current.has(observedId) ||
        endedRunIds.has(observedId)));
  // Loading covers both the actual stream and its subsequent history read.
  // Neither the old history nor a detached observation owns a successor.
  const posting = isThreadLoading && watch?.submission?.phase === "posting";
  const streamLoading =
    isThreadLoading &&
    (posting ||
      !watch ||
      (!usageRunEnded &&
        watch.source !== "unavailable" &&
        watch.source !== "status" &&
        watch.source !== "missing"));
  const inputActiveRunId = inputQuery.data?.active_run_id;
  // A queue receipt explicitly links a new active run to its predecessor.
  // It survives list replication lag without trusting unrelated stale Inputs.
  const successor =
    !streamLoading &&
    observedId &&
    inputActiveRunId &&
    inputActiveRunId !== observedId &&
    inputQuery.data?.items.some(
      (item) =>
        item.mode === "queue" &&
        item.status === "applied" &&
        item.target_run_id === observedId &&
        item.run_id === inputActiveRunId,
    );
  const conflictingInput =
    observedId &&
    endedRunIds.has(observedId) &&
    !runsQuery.isError &&
    (watch?.source !== "finished" ||
      watch.priorInputs?.active_run_id === inputActiveRunId);
  const activeFromInputs =
    inputActiveRunId &&
    (successor ||
      inputActiveRunId === activeRunId ||
      (!conflictingInput && inputQuery.data !== watch?.priorInputs)) &&
    !endedRunIds.has(inputActiveRunId) &&
    !completedRunIdsRef.current.has(inputActiveRunId)
      ? inputActiveRunId
      : undefined;
  // After a truncated stream, the old detail can hang or disappear.
  // When timestamps are missing, one lagging list cannot establish order.
  // Require another successful post-EOF read naming the same active run.
  const lastActive = useRef<{
    threadId: string;
    runId: string;
    start: number;
  } | null>(null);
  const priorActive = lastActive.current;
  const previousStart =
    priorActive &&
    priorActive.threadId === onStreamThreadId &&
    priorActive.runId === observedId
      ? priorActive.start
      : (watch?.preflightStart ?? null);
  const nextStart = runStartMicros(activeRun?.created_at);
  const candidateId =
    watch?.source === "unavailable" &&
    detailId &&
    activeRun?.thread_id === onStreamThreadId &&
    activeRunId !== observedId
      ? activeRunId
      : undefined;
  const ordered =
    previousStart !== null && nextStart !== null && previousStart !== nextStart;
  // A partial list can omit a remote run during a storage outage. Keep
  // its identity until a status read settles it or the owner changes.
  const firstListing = useRef<{
    watch: RunWatch;
    id: string;
    version: number;
  } | null>(null);
  const first = firstListing.current;
  const priorCandidate =
    first && first.watch === watch && detailId && !endedRunIds.has(first.id)
      ? first.id
      : undefined;
  const conflictId = candidateId ?? priorCandidate;
  const verifyId =
    candidateId && ordered && nextStart > previousStart
      ? undefined
      : conflictId;
  const verification = useObservedRun(
    onStreamThreadId,
    verifyId,
    UNFOLLOWED_ACTIVE_RUN_POLL_MS,
  );
  const conflictEnded =
    !!verification.data && TERMINAL_RUN_STATUSES.has(verification.data.status);
  const missingConflict =
    !candidateId &&
    !runsQuery.isError &&
    getHttpStatus(verification.error) === 404;
  useEffect(() => {
    if (conflictId && conflictEnded) completedRunIdsRef.current.add(conflictId);
    if (
      !watch ||
      !conflictId ||
      conflictEnded ||
      missingConflict ||
      !detailId
    ) {
      firstListing.current = null;
      return;
    }
    if (!candidateId || runsQuery.isError || listVersion === undefined) return;
    if (
      firstListing.current?.watch !== watch ||
      firstListing.current.id !== candidateId
    )
      firstListing.current = { watch, id: candidateId, version: listVersion };
    if (!ordered)
      void queryClient.refetchQueries(
        {
          queryKey: observedRunKey(watch.thread_id, detailId),
          exact: true,
          type: "active",
        },
        { cancelRefetch: false },
      );
  }, [
    candidateId,
    conflictId,
    conflictEnded,
    missingConflict,
    ordered,
    listVersion,
    watch,
    detailId,
    runsQuery.isError,
    queryClient,
  ]);
  // A timeout releases a stalled request, never the run. Without order,
  // confirm the competing ID directly as well as on a second fresh list.
  const replacement =
    candidateId &&
    !runsQuery.isError &&
    (ordered
      ? nextStart > previousStart
      : first &&
        first.watch === watch &&
        first.id === candidateId &&
        first.version !== listVersion &&
        !detail.isFetching &&
        (!detail.data || getHttpStatus(detail.error) === 404) &&
        !verification.isError &&
        verification.data?.run_id === candidateId &&
        ACTIVE_RUN_STATUSES.has(verification.data.status));
  const following =
    observedId &&
    !replacement &&
    !usageRunEnded &&
    watch?.source !== "missing" &&
    (watch?.source !== "joined" ||
      activeRunRejoinRef.current.inFlight ||
      isThreadLoading ||
      !activeRunId ||
      activeRunId === observedId);
  const knownActiveRunId =
    successor && activeFromInputs
      ? activeFromInputs
      : following
        ? activeFromInputs === observedId ||
          activeRunId === observedId ||
          (detail.data && ACTIVE_RUN_STATUSES.has(detail.data.status))
          ? observedId
          : undefined
        : (activeRunId ?? activeFromInputs);
  // Do not let an ordinary message (even a rejected POST) displace the
  // Save receipt while the creation page is waiting for its checkpoint.
  const [completedSearch, setCompletedSearch] = useState<string>();
  const waitingForSetup =
    bootstrap &&
    !!onFinish &&
    (!!watch?.messageId ||
      (watch?.submission?.phase === "uncertain" &&
        watch.submission.messageId !== completedSearch));
  const isResolvingRun =
    waitingForSetup ||
    (watch?.source === "unavailable" &&
      !knownActiveRunId &&
      !usageRunEnded &&
      !conflictEnded &&
      !missingConflict &&
      (!!conflictId ||
        (staleRuns &&
          !!runs?.some(
            (row) =>
              row.thread_id === onStreamThreadId &&
              row.run_id !== observedId &&
              ACTIVE_RUN_STATUSES.has(row.status) &&
              !completedRunIdsRef.current.has(row.run_id),
          ))));
  resolvingThread.current = isResolvingRun ? (onStreamThreadId ?? null) : null;
  const inputTarget =
    inputCapability && !posting && activeFromInputs === knownActiveRunId
      ? activeFromInputs
      : undefined;
  const unfollowedActiveRunId = !streamLoading ? knownActiveRunId : undefined;

  const runInputAttemptRef = useRef<{
    threadId: string;
    runId: string;
    text: string;
    mode: RunInputMode;
    files: File[];
    id: string;
    context?: Record<string, unknown>;
  } | null>(null);
  const runInputAbortRef = useRef<AbortController | null>(null);
  useEffect(
    () => () => {
      runInputAbortRef.current?.abort();
      runInputAttemptRef.current = null;
    },
    [onStreamThreadId, runInputAccount],
  );
  const sendInput = useCallback(
    async (text: string, mode: RunInputMode, files: File[] = []) => {
      const targetThread = onStreamThreadId;
      const runId = inputTarget;
      if (!targetThread || !runId)
        throw new Error(t.inputBox.runInputUnavailable);
      const previous = runInputAttemptRef.current;
      const attempt =
        previous?.threadId === targetThread &&
        previous.text === text &&
        previous.mode === mode &&
        previous.files.length === files.length &&
        previous.files.every((file, index) => file === files[index])
          ? previous
          : {
              threadId: targetThread,
              runId,
              text,
              mode,
              files,
              id: uuid(),
              context:
                mode === "queue"
                  ? buildRunContext({
                      settings: context,
                      threadId: targetThread,
                      locale,
                    })
                  : undefined,
            };
      runInputAttemptRef.current = attempt;
      const controller = new AbortController();
      runInputAbortRef.current?.abort();
      runInputAbortRef.current = controller;
      const remember = (item: RunInput) => {
        const active = watchRef.current;
        if (
          item.mode === "steer" &&
          active?.thread_id === targetThread &&
          active.run_id === item.target_run_id
        )
          publish({
            ...active,
            postedSteers: [...(active.postedSteers ?? []), item],
          });
        runInputAttemptRef.current = null;
        void queryClient.invalidateQueries({
          queryKey: runInputsKey(targetThread),
        });
        return item;
      };
      try {
        const item = await submitRunInput({
          threadId: targetThread,
          runId: attempt.runId,
          requestId: attempt.id,
          text,
          mode,
          context: attempt.context,
          files: attempt.files,
          signal: controller.signal,
        });
        if (controller.signal.aborted)
          throw new Error("thread-submission-stale");
        return remember(item);
      } catch (error) {
        if (!controller.signal.aborted) {
          const accepted = await fetchRunInputs(targetThread, controller.signal)
            .then((items) =>
              items.find(
                (x) => x.id === attempt.id && x.target_run_id === attempt.runId,
              ),
            )
            .catch(() => undefined);
          if (accepted && !controller.signal.aborted) return remember(accepted);
          // A conflict rejects this submission. Let the next user attempt
          // target the current run, but retain the original identity for
          // uncertain failures: the recent-input list may omit its receipt.
          if (
            !controller.signal.aborted &&
            runInputAttemptRef.current === attempt &&
            error instanceof GatewayApiError &&
            error.status === 409
          ) {
            runInputAttemptRef.current = null;
          }
          toast.error(t.inputBox.runInputUnavailable);
        }
        throw error;
      }
    },
    [
      context,
      inputTarget,
      locale,
      publish,
      onStreamThreadId,
      queryClient,
      t.inputBox.runInputUnavailable,
    ],
  );

  // A run observed mid-flight (remount, chat switch, rejoin) started before
  // this view did. Its record carries the same start that turn_duration uses.
  const knownActiveRun = knownActiveRunId
    ? runs?.find((run) => run.run_id === knownActiveRunId)
    : undefined;
  const knownActiveRunStartedAt =
    knownActiveRun &&
    ACTIVE_RUN_STATUSES.has(String(knownActiveRun.status)) &&
    !completedRunIdsRef.current.has(knownActiveRun.run_id)
      ? parseRunStartTime(knownActiveRun.created_at)
      : null;

  useEffect(() => {
    const start = runStartMicros(knownActiveRun?.created_at);
    if (onStreamThreadId && knownActiveRunId && start !== null)
      lastActive.current = {
        threadId: onStreamThreadId,
        runId: knownActiveRunId,
        start,
      };
  }, [onStreamThreadId, knownActiveRunId, knownActiveRun]);

  // Bootstrap clients may leave the prop unset after the SDK creates the
  // thread. Use the admitted ID until navigation changes the bound view.
  const statusThreadId = threadId ?? onStreamThreadId;
  const uncertainId =
    watch?.submission?.phase === "uncertain"
      ? watch.submission.messageId
      : undefined;
  // Status may precede the final SSE frame. Allow it to deliver the
  // result before releasing a silent reader that blocks the SDK queue.
  const [drainingReader, setDrainingReader] = useState<{
    threadId: string;
    runId: string;
    stop: typeof stopReader;
  }>();
  // A silent connection can be closed by the deadline without another
  // frame. Keep the SDK's assembled message while that reader drains.
  const drainingValues =
    drainingReader && isThreadLoading ? thread.values : undefined;
  useEffect(() => {
    const current = watchRef.current;
    if (
      !drainingReader ||
      !drainingValues?.messages?.length ||
      posting ||
      current?.thread_id !== drainingReader.threadId ||
      current.run_id !== drainingReader.runId ||
      !current.live
    )
      return;
    current.live.current = advanceReader(
      replyPosition(queryClient, current.thread_id, current.run_id),
      drainingReader.runId,
      current.live.current,
      drainingValues,
      current.messageId,
      current.postedSteers,
      current.priorInputs?.items,
    );
  }, [drainingReader, drainingValues, posting, queryClient]);
  useEffect(() => {
    if (!drainingReader) return;
    if (
      !isThreadLoading ||
      posting ||
      drainingReader.threadId !== statusThreadId
    ) {
      setDrainingReader(undefined);
      return;
    }
    const timer = setTimeout(() => {
      const current = watchRef.current;
      // The list may already identify a successor while this reader still
      // occupies the SDK queue. Its scoped storage hides that successor.
      if (
        current?.thread_id === drainingReader.threadId &&
        (current.source === "finished" || current.source === "status") &&
        current.submission?.phase !== "posting"
      )
        void drainingReader.stop();
      setDrainingReader(undefined);
    }, POLLING_READ_TIMEOUT_MS);
    return () => clearTimeout(timer);
  }, [drainingReader, isThreadLoading, posting, statusThreadId]);

  // A list can end one run and advertise its successor. Preserve the
  // reader until its notification is queued (or Save has read its result).
  const finishingTurn =
    !!onFinish &&
    usageRunEnded &&
    !watch?.submission &&
    (!!watch?.messageId ||
      (!bootstrap && (watch?.rejoined === true || !!watch?.continuation)));
  // Record terminal IDs even if a later list drops them. Fence a pending
  // Inputs read before it can claim a previous turn after this transition.
  useEffect(() => {
    if (!onStreamThreadId || onStreamThreadId !== statusThreadId || isMock)
      return;
    if (watchRef.current !== watch) return;
    const admitted =
      uncertainId && runs?.find((run) => includesSubmission(run, uncertainId));
    if (admitted && admitted.run_id !== observedId) {
      const terminal = endedRunIds.has(admitted.run_id);
      observeRun(
        { thread_id: onStreamThreadId, run_id: admitted.run_id },
        terminal ? "finished" : "status",
        uncertainId,
      );
      if (terminal)
        invalidateStoppedThreadCaches(queryClient, onStreamThreadId);
      return;
    }
    // A same-tab SDK reconnect can bypass joinStream below.
    if (
      !bootstrap &&
      observedId &&
      watch &&
      !watch.messageId &&
      !watch.submission &&
      (watch.source === "native" ||
        watch.source === "unavailable" ||
        watch.source === "joined")
    ) {
      const messageId = joinedMessageId(
        runs?.find((row) => row.run_id === observedId),
      );
      if (messageId) {
        publish({ ...watch, messageId });
        return;
      }
    }
    const newlyEnded =
      observedId &&
      watch?.source !== "finished" &&
      (endedRunIds.has(observedId) ||
        completedRunIdsRef.current.has(observedId));
    for (const id of endedRunIds) completedRunIdsRef.current.add(id);
    if (newlyEnded) {
      observeRun(
        { thread_id: onStreamThreadId, run_id: observedId },
        "finished",
      );
      if (
        isThreadLoading &&
        !posting &&
        (watch?.source === "joined" ||
          watch?.source === "native" ||
          watch?.source === "submitted")
      )
        setDrainingReader({
          threadId: onStreamThreadId,
          runId: observedId,
          stop: stopReader,
        });
      invalidateStoppedThreadCaches(queryClient, onStreamThreadId);
    }
    // Any stream can stall, including the SDK's implicit reconnect after
    // a failed POST stream. Check an admitted ID without another consumer.
    setStatusInterval(
      unfollowedActiveRunId
        ? UNFOLLOWED_ACTIVE_RUN_POLL_MS
        : streamLoading && observedId && !posting
          ? 30_000
          : false,
    );
    if (
      !finishingTurn &&
      unfollowedActiveRunId &&
      !completedRunIdsRef.current.has(unfollowedActiveRunId) &&
      (!newlyEnded || activeRunId === unfollowedActiveRunId)
    ) {
      observeRun({
        thread_id: onStreamThreadId,
        run_id: unfollowedActiveRunId,
      });
    }
  }, [
    activeRunId,
    bootstrap,
    publish,
    endedRunIds,
    finishingTurn,
    isMock,
    observedId,
    observeRun,
    onStreamThreadId,
    posting,
    queryClient,
    runs,
    statusThreadId,
    streamLoading,
    isThreadLoading,
    stopReader,
    uncertainId,
    watch,
    unfollowedActiveRunId,
  ]);

  // reconnectOnMount only knows the run id stored in this tab's
  // sessionStorage. A reopened browser or a new tab has no pointer, so recover
  // the newest active run from the server and join its resumable SSE stream.
  useEffect(() => {
    // A mount effect can discover the SDK's reconnect pointer after this
    // render read the previous active run from the query cache.
    if (
      threadIdRef.current !== (onStreamThreadId ?? null) ||
      watchRef.current !== watch
    )
      return;
    const resolvedThreadId = onStreamThreadId ?? null;
    const resolvedRunId = knownActiveRunId ?? null;
    let rejoin = activeRunRejoinRef.current;
    // A temporarily empty list must neither start a stream nor replenish the
    // retry budget when the same run reappears.
    if (
      !resolvedRunId &&
      rejoin.threadId === resolvedThreadId &&
      rejoin.runId &&
      !endedRunIds.has(rejoin.runId) &&
      !completedRunIdsRef.current.has(rejoin.runId)
    )
      return;

    if (
      rejoin.threadId !== resolvedThreadId ||
      rejoin.runId !== resolvedRunId
    ) {
      if (rejoin.retryTimer !== null) {
        clearTimeout(rejoin.retryTimer);
      }
      if (rejoin.attempts > 0 && rejoin.threadId && rejoin.runId) {
        clearReconnectRun(rejoin.threadId, rejoin.runId);
      }
      rejoin = createActiveRunRejoinState(resolvedThreadId, resolvedRunId);
      activeRunRejoinRef.current = rejoin;
    }

    if (
      finishingTurn ||
      !resolvedThreadId ||
      !resolvedRunId ||
      completedRunIdsRef.current.has(resolvedRunId) ||
      (watch?.source === "unavailable" && watch.run_id === resolvedRunId) ||
      rejoin.inFlight ||
      rejoin.retryTimer !== null ||
      rejoin.settled ||
      rejoin.attempts >= MAX_ACTIVE_RUN_REJOIN_ATTEMPTS ||
      isThreadLoading
    ) {
      return;
    }

    // A matching pointer means the SDK's native same-tab reconnect owns this
    // run. Do not create a second SSE consumer; if that reconnect fails,
    // scheduleActiveRunRejoinRetry releases the pointer.
    if (readReconnectRun(resolvedThreadId) === resolvedRunId) {
      return;
    }

    rejoin.attempts += 1;
    rejoin.inFlight = true;
    observeRun(
      { thread_id: resolvedThreadId, run_id: resolvedRunId },
      "joined",
      bootstrap ? undefined : joinedMessageId(knownActiveRun),
    );
    rememberReconnectRun(resolvedThreadId, resolvedRunId);
    void joinStream(resolvedRunId);
  }, [
    bootstrap,
    endedRunIds,
    finishingTurn,
    knownActiveRun,
    knownActiveRunId,
    observeRun,
    watch,
    activeRunRejoinRetry,
    isThreadLoading,
    joinStream,
    onStreamThreadId,
  ]);

  useEffect(
    () => () => {
      const rejoin = activeRunRejoinRef.current;
      if (rejoin.threadId !== (onStreamThreadId ?? null)) {
        return;
      }
      if (rejoin.retryTimer !== null) {
        clearTimeout(rejoin.retryTimer);
      }
      if (rejoin.attempts > 0 && rejoin.threadId && rejoin.runId) {
        clearReconnectRun(rejoin.threadId, rejoin.runId);
      }
      activeRunRejoinRef.current = createActiveRunRejoinState();
    },
    [onStreamThreadId],
  );

  // A disconnect can precede the first durable run record. While neither
  // source confirms activity, probe only status, independently of SSE retries.
  const missingRunId =
    !streamLoading && !knownActiveRunId && !usageRunEnded
      ? observedId
      : undefined;
  const probeId = missingRunId ?? uncertainId;
  useRunPollingDeadline(statusThreadId, !!probeId || !!pollInterval, runsQuery);
  useEffect(() => {
    if (
      !statusThreadId ||
      onStreamThreadId !== statusThreadId ||
      !probeId ||
      isMock
    )
      return;
    let cancelled = false;
    let delay = UNFOLLOWED_ACTIVE_RUN_POLL_MS;
    let timer: ReturnType<typeof setTimeout>;
    const schedule = () => {
      timer = setTimeout(() => {
        if (!focusManager.isFocused()) {
          schedule();
          return;
        }
        if (missingRunId) {
          void queryClient.refetchQueries(
            {
              queryKey: observedRunKey(statusThreadId, missingRunId),
              exact: true,
              type: "active",
            },
            { cancelRefetch: false },
          );
        }
        const list = queryClient.refetchQueries(
          { queryKey: ["thread", statusThreadId], exact: true, type: "active" },
          { cancelRefetch: false },
        );
        // Only an ambiguous POST has a bounded search. Count completed
        // attempts for it, not ticks sharing a single stalled request.
        if (!missingRunId && delay === 16_000) {
          // Do not lock the composer indefinitely if admission stays unknown.
          if (bootstrap)
            void list.then(() => {
              if (!cancelled) setCompletedSearch(probeId);
            });
          return;
        }
        delay = Math.min(delay * 2, 16_000);
        if (missingRunId) schedule();
        else
          void list.then(() => {
            if (!cancelled) schedule();
          });
      }, delay);
    };
    schedule();
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [
    bootstrap,
    isMock,
    missingRunId,
    probeId,
    onStreamThreadId,
    queryClient,
    statusThreadId,
  ]);

  const stopThread = useCallback(async () => {
    settlePendingApproval(false);
    const stoppedThreadId =
      threadIdRef.current ?? displayThreadId ?? threadId ?? null;
    const pendingReplay = pendingPreparedReplayRef.current;
    const current = watchRef.current;
    const pointer = stoppedThreadId ? readReconnectRun(stoppedThreadId) : null;
    const ownedId =
      current?.thread_id === stoppedThreadId &&
      current.submission?.phase !== "posting" &&
      current.run_id &&
      !completedRunIdsRef.current.has(current.run_id)
        ? current.run_id
        : undefined;
    // During gap hydration the pointer may be absent or already belong
    // to a different reader. Only the observed run is ours to cancel.
    const directCancelId =
      !isMock && stoppedThreadId && !posting
        ? streamLoading
          ? pointer !== ownedId
            ? ownedId
            : undefined
          : (knownActiveRunId ?? ownedId)
        : undefined;
    const runId = directCancelId ?? ownedId ?? knownActiveRunId;
    if (
      stoppedThreadId &&
      !isMock &&
      !posting &&
      runId &&
      !completedRunIdsRef.current.has(runId)
    ) {
      // Abort can release a native reader before cancellation reaches the
      // Gateway. Keep checking status without reopening that same stream.
      const rejoin = activeRunRejoinRef.current;
      if (rejoin.threadId === stoppedThreadId && rejoin.runId === runId)
        rejoin.settled = true;
      observeRun({ thread_id: stoppedThreadId, run_id: runId });
    }
    await stopThreadAndInvalidateCaches(
      queryClient,
      async () => {
        if (!directCancelId || streamLoading) await thread.stop();
        if (directCancelId && stoppedThreadId)
          await getAPIClient(isMock).runs.cancel(
            stoppedThreadId,
            directCancelId,
          );
      },
      stoppedThreadId,
      isMock,
    );
    if (pendingReplay) {
      setOptimisticMessages([]);
      setOptimisticThreadId(null);
      clearPreparedReplayMasks(pendingReplay);
    }
  }, [
    clearPreparedReplayMasks,
    displayThreadId,
    knownActiveRunId,
    observeRun,
    posting,
    streamLoading,
    isMock,
    queryClient,
    settlePendingApproval,
    thread,
    threadId,
  ]);

  const hasVisibleStreamState =
    Boolean(threadId) || liveMessagesThreadId === currentViewThreadId;
  const persistedMessages = useMemo(() => {
    if (!hasVisibleStreamState) {
      return EMPTY_MESSAGES;
    }
    const filtered = thread.messages.filter(
      (message) => !message.id || !pendingSupersededMessageIds.has(message.id),
    );
    // The SDK getter mints a fresh [] on every read while the stream has no
    // values; normalize to a stable identity so downstream effects keyed on
    // this array cannot re-fire (and setState-loop) on idle renders.
    return filtered.length === 0 ? EMPTY_MESSAGES : filtered;
  }, [hasVisibleStreamState, pendingSupersededMessageIds, thread.messages]);
  const visibleHistory = useMemo(
    () => (threadId ? history : []),
    [history, threadId],
  );
  // Render-facing coalesced snapshot. Optimistic-input confirmation and the
  // turn anchor observe THIS snapshot — the same frames the user sees — so a
  // human echo landing in the per-chunk SDK array one coalesce interval early
  // can no longer withdraw the local input before the snapshot shows it.
  // Refs, summarization capture, and token-usage tracking keep consuming the
  // per-chunk `persistedMessages` array above, unchanged.
  const renderMessages = useCoalescedStreamMessages(
    persistedMessages,
    thread.isLoading,
  );
  const humanMessageCount = renderMessages.filter(
    (m) => m.type === "human",
  ).length;
  const latestMessageCountsRef = useRef({ humanMessageCount });
  const sendInFlightRef = useRef(false);
  const messagesRef = useRef<Message[]>([]);
  // Non-null only after a turn submitted by this mounted client. Keep it after
  // finish/stop/error because the SDK can retain its transient event order in
  // the settled frame. The next local submit replaces it and a thread switch or
  // replay gap clears it. An empty set is meaningful for a new thread and must
  // not be confused with a reconnect that has no local turn anchor.
  const localTurnAnchorRef = useRef<LocalTurnAnchor | null>(null);
  // Current-stream lifecycle bridge for messages removed from the checkpoint
  // tail before the canonical run-event page refetch observes the journal
  // flush. It is never appended into useThreadHistory's persisted pages.
  const transientHistoryBridgeRef = useRef<Message[]>([]);
  // Full identity order of each captured checkpoint. Confirmed bridge entries
  // are pruned from the message buffer, but remain here as non-rendering
  // anchors so an older rescue can be placed before a newest-first page.
  const transientHistoryOrderRef = useRef<readonly string[]>([]);
  const transientHistoryThreadIdRef = useRef<string | null>(null);
  // The run-scoped committed display ledger supplies message objects when a
  // compaction replacement outruns React or several rolling checkpoint windows
  // pass between compactions. The merged order separately anchors those
  // objects against canonical history.
  const renderedMessageSnapshotRef = useRef<{
    threadId: string | null;
    messages: Message[];
    order: readonly string[];
  }>({
    threadId: null,
    messages: EMPTY_MESSAGES,
    order: EMPTY_MESSAGE_IDENTITIES,
  });
  const summarizedRef = useRef<Set<string>>(null);
  // Track human message count before sending to prevent clearing optimistic
  // messages before the server's human message arrives (e.g. when AI messages
  // from "messages-tuple" events arrive before the input human message from
  // "values" events).
  const prevHumanMsgCountRef = useRef(humanMessageCount);

  latestMessageCountsRef.current = { humanMessageCount };
  summarizedRef.current ??= new Set<string>();

  // Reset thread-local pending UI state when switching between threads so
  // optimistic messages and in-flight guards do not leak across chat views.
  useEffect(() => {
    startedRef.current = false;
    sendInFlightRef.current = false;
    settlePendingApproval(false);
    messagesRef.current = [];
    transientHistoryBridgeRef.current = [];
    transientHistoryOrderRef.current = [];
    transientHistoryThreadIdRef.current = null;
    renderedMessageSnapshotRef.current = {
      threadId: null,
      messages: EMPTY_MESSAGES,
      order: EMPTY_MESSAGE_IDENTITIES,
    };
    summarizedRef.current = new Set<string>();
    pendingPreparedReplayRef.current = null;
    setPendingSupersededRunIds(new Set());
    setPendingSupersededMessageIds(new Set());
    prevHumanMsgCountRef.current =
      latestMessageCountsRef.current.humanMessageCount;
    return () => settlePendingApproval(false);
  }, [settlePendingApproval, threadId]);

  // Confirming a new thread only assigns its SDK id; the displayed
  // conversation and its submitted human anchor have not changed.
  useEffect(() => {
    localTurnAnchorRef.current = null;
  }, [currentViewThreadId]);

  // Release entries individually once canonical history confirms their stable
  // identities. Keep unconfirmed entries across failure/refetch within this
  // page lifecycle so a temporary persistence gap cannot hide a turn.
  useEffect(() => {
    transientHistoryBridgeRef.current = pruneConfirmedTransientMessages(
      transientHistoryBridgeRef.current,
      visibleHistory,
    );
    if (transientHistoryBridgeRef.current.length === 0) {
      transientHistoryOrderRef.current = [];
      transientHistoryThreadIdRef.current = null;
    }
  }, [visibleHistory]);

  useEffect(() => {
    if (optimisticThreadId && optimisticThreadId !== currentViewThreadId) {
      setOptimisticMessages([]);
      setOptimisticThreadId(null);
    }
    if (liveMessagesThreadId && liveMessagesThreadId !== currentViewThreadId) {
      setLiveMessagesThreadId(null);
    }
  }, [currentViewThreadId, liveMessagesThreadId, optimisticThreadId]);

  // Clear optimistic when server messages arrive.
  // For messages with a human optimistic message, wait until the server's
  // human message has arrived in the RENDER SNAPSHOT — identity match first,
  // human-count growth of the rendered frames as fallback for runtime-re-keyed
  // first turns — never in the unthrottled per-chunk array, which would
  // withdraw the local input one coalesce interval before the user can see
  // its confirmed copy.
  const optimisticMessageCount = optimisticMessages.length;
  const hasHumanOptimistic = optimisticMessages.some((m) => m.type === "human");
  useEffect(() => {
    if (optimisticMessageCount === 0) return;

    const newHumanMsgArrived = humanMessageCount > prevHumanMsgCountRef.current;

    if (!hasHumanOptimistic || newHumanMsgArrived) {
      setOptimisticMessages([]);
      setOptimisticThreadId(null);
    }
  }, [hasHumanOptimistic, humanMessageCount, optimisticMessageCount]);

  useEffect(() => {
    if (
      optimisticMessageCount > 0 &&
      areOptimisticMessagesConfirmed(optimisticMessages, renderMessages)
    ) {
      setOptimisticMessages([]);
      setOptimisticThreadId(null);
    }
  }, [optimisticMessageCount, optimisticMessages, renderMessages]);

  const sendMessage = useCallback(
    async (
      threadId: string,
      message: PromptInputMessage,
      extraContext?: Record<string, unknown>,
      options?: SendMessageOptions,
    ) => {
      if (sendInFlightRef.current || resolvingThread.current === threadId)
        return;
      sendInFlightRef.current = true;

      const text = message.text.trim();
      const leading = message.text.length - message.text.trimStart().length;
      let additionalKwargs = options?.additionalKwargs;
      if (leading && additionalKwargs?.[WORKER_REFERENCES_KWARG]) {
        additionalKwargs = {
          ...additionalKwargs,
          [WORKER_REFERENCES_KWARG]: buildWorkerReferenceMetadata(
            shiftWorkerReferenceSpans(
              readWorkerReferences(additionalKwargs, message.text),
              text,
              -leading,
            ),
          ),
        };
      }

      // Capture the current human message count before showing optimistic
      // messages so we can wait for the server's copy of the user input.
      prevHumanMsgCountRef.current = humanMessageCount;
      const baselineIdentities = new Set(
        persistedMessages
          .map(messageIdentity)
          .filter((id): id is string => Boolean(id)),
      );
      // One client-generated id for this turn's human input: the optimistic
      // display copy and the submitted message share it, so the render
      // snapshot confirms the exact identity it already shows instead of the
      // ordering repair guessing from the baseline (a compaction-trimmed
      // checkpoint must never promote an older history-only human into this
      // turn's anchor).
      const hideFromUI = options?.additionalKwargs?.hide_from_ui === true;
      const humanMessageId = `${LOCAL_HUMAN_MESSAGE_ID_PREFIX}${uuid()}`;
      localTurnAnchorRef.current = {
        threadId,
        humanIdentity: hideFromUI ? null : `message:${humanMessageId}`,
        baselineIdentities,
        preSubmitHistoryIdentities: new Set(
          visibleHistory.map(messageIdentity).filter(isNonEmptyString),
        ),
        preSubmitBridgeIdentities: new Set(
          transientHistoryThreadIdRef.current === threadId
            ? transientHistoryBridgeRef.current
                .map(messageIdentity)
                .filter(isNonEmptyString)
            : EMPTY_MESSAGE_IDENTITIES,
        ),
        preSubmitMaxSeq: maxMessageSeq([
          ...visibleHistory,
          ...persistedMessages,
        ]),
      };

      // Build optimistic files list with uploading status
      const optimisticFiles: FileInMessage[] = (message.files ?? []).map(
        (f) => ({
          filename: f.filename ?? "",
          size: 0,
          status: "uploading" as const,
        }),
      );

      const newOptimistic: Message[] = [];
      if (!hideFromUI) {
        newOptimistic.push({
          type: "human",
          id: humanMessageId,
          content: text ? [{ type: "text", text }] : "",
          additional_kwargs: buildHumanMessageAdditionalKwargs(
            additionalKwargs,
            optimisticFiles,
          ),
        });
      }

      if (optimisticFiles.length > 0 && !hideFromUI) {
        // Mock AI message while files are being uploaded
        newOptimistic.push({
          type: "ai",
          id: `opt-ai-${Date.now()}`,
          content: t.uploads.uploadingFiles,
          additional_kwargs: { element: "task" },
        });
      }
      setOptimisticThreadId(threadId);
      setLiveMessagesThreadId(threadId);
      setOptimisticMessages(newOptimistic);

      listeners.current.onSend?.(threadId);

      // Shared by the optimistic bubble and the submit, so the files the
      // user sees are exactly the files that are sent.
      let uploadedFiles: FileInMessage[] = [];

      try {
        // Upload files first if any
        if (message.files && message.files.length > 0) {
          setIsUploading(true);
          try {
            if (!threadId) {
              throw new Error("Thread is not ready for file upload.");
            }

            {
              let uploadResponse;
              if (options?.attachmentUploads) {
                uploadResponse = {
                  files: await options.attachmentUploads.uploadAll(
                    threadId,
                    message.files,
                  ),
                };
              } else {
                const converted = await Promise.all(
                  message.files.map((part) => promptInputFilePartToFile(part)),
                );
                const files = converted.filter(
                  (file): file is File => file !== null,
                );
                if (files.length !== converted.length)
                  throw new Error(
                    "Failed to prepare attachments for upload. Please retry.",
                  );
                uploadResponse = await uploadFiles(threadId, files);
              }
              uploadedFiles = uploadResponse.files.map((info) => ({
                filename: info.filename,
                size: info.size,
                path: info.virtual_path,
                status: "uploaded" as const,
              }));

              // Update optimistic human message with uploaded status + paths
              setOptimisticMessages((messages) => {
                if (messages.length > 1 && messages[0]) {
                  const humanMessage: Message = messages[0];
                  return [
                    {
                      ...humanMessage,
                      additional_kwargs: buildHumanMessageAdditionalKwargs(
                        additionalKwargs,
                        uploadedFiles,
                      ),
                    },
                    ...messages.slice(1),
                  ];
                }
                return messages;
              });
            }
          } catch (error) {
            const errorMessage =
              error instanceof Error
                ? error.message
                : "Failed to upload files.";
            toast.error(
              error instanceof AttachmentUploadError && error.code !== "failed"
                ? t.uploads.notReady
                : errorMessage,
            );
            setOptimisticMessages([]);
            setOptimisticThreadId(null);
            setLiveMessagesThreadId(null);
            throw error;
          } finally {
            setIsUploading(false);
          }
        }

        // Attachments are uploaded, so the send is genuinely dispatched and
        // callers can drop one-time state. A failed upload rejected above
        // without reaching here, leaving that state for a retry.
        pausedRunContextsRef.current.set(threadId, {
          extraContext,
          conversationReferences: options?.conversationReferences
            ? [...options.conversationReferences]
            : undefined,
        });
        beginSubmission(threadId, humanMessageId, options?.onAdmission);
        options?.onSent?.();
        await thread.submit(
          {
            messages: buildThreadSubmitMessages({
              text,
              additionalKwargs,
              additionalInputMessages: options?.additionalInputMessages,
              filesForSubmit: uploadedFiles,
              humanMessageId,
            }),
          },
          {
            threadId: threadId,
            // No streamSubgraphs: subtask progress arrives via root-namespace
            // custom events, while subgraph frames would leak a delegated
            // subagent's values/messages into the thread view (#4399).
            streamResumable: true,
            config: {
              recursion_limit: THREAD_RUN_RECURSION_LIMIT,
            },
            context: buildRunContext({
              settings: { ...context, ...options?.resolvedSelection },
              threadId,
              locale,
              extraContext,
              conversationReferences: options?.conversationReferences,
            }),
          },
        );
        void queryClient.invalidateQueries({ queryKey: ["threads", "search"] });
        void queryClient.invalidateQueries({
          queryKey: INFINITE_THREADS_QUERY_KEY_PREFIX,
        });
      } catch (error) {
        setOptimisticMessages([]);
        setOptimisticThreadId(null);
        setLiveMessagesThreadId(null);
        setIsUploading(false);
        localTurnAnchorRef.current = null;
        throw error;
      } finally {
        sendInFlightRef.current = false;
      }
    },
    [
      beginSubmission,
      thread,
      t.uploads.uploadingFiles,
      t.uploads.notReady,
      locale,
      context,
      queryClient,
      humanMessageCount,
      persistedMessages,
      visibleHistory,
    ],
  );

  const submitHitlApproval = useCallback(
    async (
      threadId: string,
      request: HitlApprovalRequest,
      responses: HitlApprovalResponse[],
    ) => {
      if (request.transport === "live") {
        if (
          threadId !== onStreamThreadId ||
          !liveApprovals.data?.requests?.some(
            (pending) =>
              pending.request_id === request.request_id &&
              pending.run_id === request.run_id,
          )
        )
          return false;
        try {
          await submitLiveApproval(threadId, request, responses);
          await queryClient.invalidateQueries({
            queryKey: approvalsKey(threadId, runInputAccount),
          });
          return true;
        } catch (error) {
          await queryClient.invalidateQueries({
            queryKey: approvalsKey(threadId, runInputAccount),
          });
          toast.error(getStreamErrorMessage(error));
          return false;
        }
      }
      if (thread.isLoading || sendInFlightRef.current) return false;
      const expected = new Set(
        request.actions.map((action) => action.tool_call_id),
      );
      const responseIds = new Set<string>();
      const valid =
        responses.length === request.actions.length &&
        responses.every((response) => {
          const action = request.actions.find(
            (candidate) => candidate.tool_call_id === response.tool_call_id,
          );
          if (
            !action ||
            responseIds.has(response.tool_call_id) ||
            response.request_id !== action.request_id ||
            response.source !== "hitl_approval" ||
            response.response_kind !== "option" ||
            !request.allowed_decisions.includes(response.option_id) ||
            response.value.length > 2000 ||
            (response.option_id === "approve" && response.value !== "")
          ) {
            return false;
          }
          responseIds.add(response.tool_call_id);
          return true;
        });
      if (!valid || responseIds.size !== expected.size) return false;

      const timedOutApproval = timedOutApprovalSubmissionRef.current;
      if (
        timedOutApproval?.threadId === threadId &&
        timedOutApproval.requestId !== request.request_id
      ) {
        // Without a request ID echo, a different resume cannot safely share
        // the thread until the timed-out request resolves or disappears.
        void queryClient.invalidateQueries({
          queryKey: ["thread", "metadata", threadId],
        });
        return false;
      }

      sendInFlightRef.current = true;
      // ES2022 target: Promise.withResolvers is not in the configured libs.
      let resolveAccepted!: (accepted: boolean) => void;
      const accepted = new Promise<boolean>((resolve) => {
        resolveAccepted = resolve;
      });
      const submission: PendingApprovalSubmission = {
        threadId,
        requestId: request.request_id,
        requestIds: request.actions.map((action) => action.request_id),
        resolve: resolveAccepted,
        timeout: undefined,
      };
      pendingApprovalSubmissionRef.current = submission;
      try {
        submission.timeout = window.setTimeout(() => {
          if (pendingApprovalSubmissionRef.current === submission) {
            timedOutApprovalSubmissionRef.current = {
              threadId,
              requestId: request.request_id,
            };
            toast.error(t.humanInput.approval.submitTimeout);
            void stopThread().catch((error: unknown) => {
              toast.error(getStreamErrorToastMessage(error, t));
            });
          }
        }, HITL_APPROVAL_ACCEPTANCE_TIMEOUT_MS);
        const pausedContext = pausedRunContextsRef.current.get(threadId);
        // assistantId is fixed on this useStream instance and is therefore the
        // same lead/custom agent used by the paused run.
        beginSubmission(threadId, undefined, undefined, expected);
        const queued = thread.submit(
          null,
          buildHitlApprovalSubmitOptions({
            threadId,
            settings: context,
            responses,
            extraContext: pausedContext?.extraContext,
            conversationReferences: pausedContext?.conversationReferences,
          }),
        );
        // submit() resolves when the SDK has queued consumption, not when the
        // Gateway has accepted the resume. Acceptance can arrive first, while
        // onError, onFinish, abort, and the deadline can unblock a submit that
        // never settles. Only onCreated proves acceptance.
        const outcome = await Promise.race([
          queued.then(() => "queued" as const),
          accepted,
        ]);
        const wasAccepted = outcome === "queued" ? await accepted : outcome;
        if (wasAccepted) {
          void queryClient.invalidateQueries({
            queryKey: ["thread", "metadata", threadId],
          });
          void queryClient.invalidateQueries({
            queryKey: ["thread", threadId],
          });
        }
        return wasAccepted;
      } catch (error) {
        if (
          timedOutApprovalSubmissionRef.current?.threadId === threadId &&
          timedOutApprovalSubmissionRef.current.requestId === request.request_id
        ) {
          timedOutApprovalSubmissionRef.current = null;
        }
        if (pendingApprovalSubmissionRef.current === submission) {
          settlePendingApproval(false);
        }
        toast.error(getStreamErrorToastMessage(error, t, true));
        return false;
      } finally {
        sendInFlightRef.current = false;
      }
    },
    [
      beginSubmission,
      context,
      queryClient,
      settlePendingApproval,
      stopThread,
      t,
      thread,
      onStreamThreadId,
      liveApprovals.data,
      runInputAccount,
    ],
  );

  const submitPreparedReplay = useCallback(
    async <TPrepared extends RegeneratePrepareResponse>({
      threadId,
      prepare,
      getSupersededMessageIds,
      getOptimisticMessages,
    }: {
      threadId: string;
      prepare: () => Promise<TPrepared>;
      getSupersededMessageIds: (prepared: TPrepared) => string[];
      getOptimisticMessages?: (prepared: TPrepared) => Message[];
    }) => {
      if (sendInFlightRef.current || !threadId) {
        return false;
      }
      sendInFlightRef.current = true;
      prevHumanMsgCountRef.current = humanMessageCount;
      const baselineIdentities = new Set(
        persistedMessages
          .map(messageIdentity)
          .filter((id): id is string => Boolean(id)),
      );
      localTurnAnchorRef.current = {
        threadId,
        // Replay turns submit no new visible human; an edit replay adopts the
        // prepare response's replacement identity once it lands below.
        humanIdentity: null,
        baselineIdentities,
        preSubmitHistoryIdentities: new Set(
          visibleHistory.map(messageIdentity).filter(isNonEmptyString),
        ),
        preSubmitBridgeIdentities: new Set(
          transientHistoryThreadIdRef.current === threadId
            ? transientHistoryBridgeRef.current
                .map(messageIdentity)
                .filter(isNonEmptyString)
            : EMPTY_MESSAGE_IDENTITIES,
        ),
        preSubmitMaxSeq: maxMessageSeq([
          ...visibleHistory,
          ...persistedMessages,
        ]),
      };
      setLiveMessagesThreadId(threadId);
      listeners.current.onSend?.(threadId);
      let preparedSupersededRunId: string | null = null;
      let preparedSupersededMessageIds: string[] = [];

      try {
        const prepared = await prepare();
        beginSubmission(threadId);
        preparedSupersededRunId = prepared.target_run_id;
        preparedSupersededMessageIds = getSupersededMessageIds(prepared);
        prevHumanMsgCountRef.current = countHumanMessagesExcludingSuperseded(
          persistedMessages,
          preparedSupersededMessageIds,
        );
        const replacementHumanMessageId =
          "replacement_human_message_id" in prepared &&
          typeof prepared.replacement_human_message_id === "string"
            ? prepared.replacement_human_message_id
            : undefined;
        const replayAnchor = localTurnAnchorRef.current;
        if (replayAnchor?.threadId === threadId && replacementHumanMessageId) {
          // The edit replay reuses the server-prepared replacement identity;
          // supersede semantics stay with the prepare response.
          localTurnAnchorRef.current = {
            ...replayAnchor,
            humanIdentity: `message:${replacementHumanMessageId}`,
          };
        }
        const pendingReplay: PendingPreparedReplayMask = {
          kind: replacementHumanMessageId ? "edit" : "regenerate",
          targetRunId: prepared.target_run_id,
          supersededMessageIds: preparedSupersededMessageIds,
          replacementHumanMessageId,
        };
        pendingPreparedReplayRef.current = pendingReplay;
        setPendingSupersededRunIds((current) => {
          const next = new Set(current);
          next.add(prepared.target_run_id);
          return next;
        });
        setPendingSupersededMessageIds((current) => {
          const next = new Set(current);
          for (const id of preparedSupersededMessageIds) {
            next.add(id);
          }
          return next;
        });

        const nextOptimisticMessages = getOptimisticMessages?.(prepared) ?? [];
        if (nextOptimisticMessages.length > 0) {
          setOptimisticThreadId(threadId);
          setOptimisticMessages(nextOptimisticMessages);
        }

        pausedRunContextsRef.current.set(threadId, {});
        await thread.submit(prepared.input, {
          threadId,
          checkpoint: prepared.checkpoint,
          metadata: prepared.metadata,
          // No streamSubgraphs — same contract as the main submit path (#4399).
          streamResumable: true,
          config: {
            recursion_limit: THREAD_RUN_RECURSION_LIMIT,
          },
          // Replaying a turn never carries conversation references: the grant
          // is per send, so a regenerate or edit runs without them unless the
          // user attaches them again.
          context: buildRunContext({ settings: context, threadId, locale }),
        });
        void queryClient.invalidateQueries({ queryKey: ["thread", threadId] });
        void queryClient.invalidateQueries({ queryKey: ["threads", "search"] });
        void queryClient.invalidateQueries({
          queryKey: INFINITE_THREADS_QUERY_KEY_PREFIX,
        });
        void queryClient.invalidateQueries({
          queryKey: threadHistoryQueryKey(threadId),
        });
        return true;
      } catch (error) {
        setOptimisticMessages([]);
        setOptimisticThreadId(null);
        setLiveMessagesThreadId(null);
        localTurnAnchorRef.current = null;
        if (preparedSupersededRunId) {
          const supersededRunId = preparedSupersededRunId;
          pendingPreparedReplayRef.current = null;
          setPendingSupersededRunIds((current) =>
            removeSetItems(current, [supersededRunId]),
          );
          setPendingSupersededMessageIds((current) =>
            removeSetItems(current, preparedSupersededMessageIds),
          );
        }
        toast.error(getStreamErrorToastMessage(error, t));
        return false;
      } finally {
        sendInFlightRef.current = false;
      }
    },
    [
      beginSubmission,
      context,
      locale,
      humanMessageCount,
      persistedMessages,
      queryClient,
      t,
      thread,
      visibleHistory,
    ],
  );

  const regenerateMessage = useCallback(
    async (
      threadId: string,
      messageId: string,
      supersededMessageIds: string[] = [messageId],
    ) => {
      if (!messageId) {
        return false;
      }
      return submitPreparedReplay({
        threadId,
        prepare: async () => {
          const response = await fetch(
            `${getBackendBaseURL()}/api/threads/${encodeURIComponent(
              threadId,
            )}/runs/regenerate/prepare`,
            {
              method: "POST",
              headers: {
                "Content-Type": "application/json",
              },
              credentials: "include",
              body: JSON.stringify({ message_id: messageId }),
            },
          );
          if (!response.ok) {
            throw new Error(await readResponseErrorMessage(response));
          }
          return (await response.json()) as RegeneratePrepareResponse;
        },
        getSupersededMessageIds: () => supersededMessageIds,
      });
    },
    [submitPreparedReplay],
  );

  const editAndRegenerateMessage = useCallback(
    async (
      threadId: string,
      humanMessageId: string,
      replacementText: string,
      additionalKwargs?: Record<string, unknown>,
      workerReferences?: WorkerReferencePayload[],
    ) => {
      if (!humanMessageId) {
        return false;
      }
      return submitPreparedReplay<EditRegeneratePrepareResponse>({
        threadId,
        prepare: async () => {
          const response = await fetch(
            `${getBackendBaseURL()}/api/threads/${encodeURIComponent(
              threadId,
            )}/runs/edit-regenerate/prepare`,
            {
              method: "POST",
              headers: {
                "Content-Type": "application/json",
              },
              credentials: "include",
              body: JSON.stringify({
                human_message_id: humanMessageId,
                replacement_text: replacementText,
                worker_references: workerReferences,
              }),
            },
          );
          if (!response.ok) {
            throw new Error(await readResponseErrorMessage(response));
          }
          const prepared =
            (await response.json()) as EditRegeneratePrepareResponse;
          if (!additionalKwargs || !Array.isArray(prepared.input.messages)) {
            return prepared;
          }
          const messages = [...prepared.input.messages];
          for (let index = messages.length - 1; index >= 0; index -= 1) {
            const message = messages[index];
            if (message?.type !== "human") continue;
            messages[index] = {
              ...message,
              additional_kwargs: {
                ...message.additional_kwargs,
                ...additionalKwargs,
              },
            };
            break;
          }
          return { ...prepared, input: { ...prepared.input, messages } };
        },
        getSupersededMessageIds: (prepared) => prepared.source_message_ids,
        getOptimisticMessages: (prepared) => prepared.input.messages ?? [],
      });
    },
    [submitPreparedReplay],
  );

  // Cache the latest thread messages in a ref to compare against incoming history messages for deduplication,
  // and to allow access to the full message list in onUpdateEvent without causing re-renders.
  if (persistedMessages.length >= messagesRef.current.length) {
    messagesRef.current = persistedMessages;
  }

  const rawVisibleOptimisticMessages = getVisibleOptimisticMessages(
    optimisticThreadId === currentViewThreadId ? optimisticMessages : [],
    prevHumanMsgCountRef.current,
    humanMessageCount,
  );
  const visibleOptimisticMessages =
    rawVisibleOptimisticMessages.length === 0
      ? EMPTY_MESSAGES
      : rawVisibleOptimisticMessages;

  const transientHistoryOrder =
    transientHistoryBridgeRef.current.length > 0 &&
    transientHistoryThreadIdRef.current === threadId
      ? mergeTransientHistoryBridgeOrder(
          transientHistoryOrderRef.current,
          persistedMessages,
        )
      : transientHistoryOrderRef.current;
  const previouslyRenderedOrder =
    renderedMessageSnapshotRef.current.threadId === threadId
      ? renderedMessageSnapshotRef.current.order
      : EMPTY_MESSAGE_IDENTITIES;

  // Commit the extended non-rendering order skeleton after React commits this
  // render. The local value above keeps this render correctly anchored without
  // mutating a ref during render.
  useEffect(() => {
    if (
      transientHistoryBridgeRef.current.length > 0 &&
      transientHistoryThreadIdRef.current === threadId
    ) {
      transientHistoryOrderRef.current = mergeTransientHistoryBridgeOrder(
        transientHistoryOrderRef.current,
        persistedMessages,
      );
    }
  }, [persistedMessages, threadId]);

  const streamingRunId = thread.isLoading ? knownActiveRunId : undefined;
  // The transient-bridge refs mutate in lockstep with stream/history updates
  // already captured by these deps, and resolveTransientHistoryBridge is
  // idempotent for entries canonical history has absorbed, so memoizing on the
  // coalesced snapshot cannot pin a stale bridge.
  const mergedMessages = useMemo(() => {
    const effectiveHistory = resolveThreadTransientHistoryBridge(
      visibleHistory,
      transientHistoryBridgeRef.current,
      transientHistoryThreadIdRef.current,
      threadId,
      transientHistoryOrder,
      previouslyRenderedOrder,
    );
    const merged = mergeMessages(
      effectiveHistory,
      renderMessages,
      visibleOptimisticMessages,
    );
    const localTurnAnchor =
      localTurnAnchorRef.current?.threadId === currentViewThreadId
        ? localTurnAnchorRef.current
        : null;
    const canonicalHistoryIdentities = new Set(
      visibleHistory.map(messageIdentity).filter(isNonEmptyString),
    );
    // Only established history known to predate this local submit may be moved
    // across its human anchor. The fixed identity snapshots cover messages
    // already loaded from REST and pre-existing transient-bridge rescue; the
    // authoritative seq boundary also admits older pages that finish loading
    // after submit. Post-submit rescue and later external turns stay outside.
    const confirmedHistoryIdentities = getConfirmedPreSubmitHistoryIdentities(
      visibleHistory,
      localTurnAnchor,
    );
    // The current turn's run(s): visible ai/tool steps that appear in the live
    // checkpoint but are neither part of the pre-submit baseline nor already
    // canonical REST history. These are output from the in-flight submit and
    // must never be moved before their human.
    const currentTurnRunIds = getCurrentTurnRunIds(
      renderMessages,
      localTurnAnchor ? localTurnAnchor.baselineIdentities : null,
      canonicalHistoryIdentities,
    );
    if (localTurnAnchor?.humanIdentity) {
      // The surviving merged copy of the submitted human can be the run_id-less
      // optimistic one; recover the run from any rendered or canonical copy so
      // an interrupt-flushed current-run step is still recognised as ours.
      const anchorRunId =
        findMessageRunIdByIdentity(
          renderMessages,
          localTurnAnchor.humanIdentity,
        ) ??
        findMessageRunIdByIdentity(
          effectiveHistory,
          localTurnAnchor.humanIdentity,
        );
      if (anchorRunId) {
        currentTurnRunIds.add(anchorRunId);
      }
    }
    return localTurnAnchor === null
      ? restoreReconnectedTurnMessageOrder(
          merged,
          renderMessages,
          streamingRunId,
        )
      : restoreLocalTurnMessageOrder(
          merged,
          localTurnAnchor.baselineIdentities,
          confirmedHistoryIdentities,
          currentTurnRunIds,
          localTurnAnchor.humanIdentity,
          canonicalHistoryIdentities,
        );
  }, [
    currentViewThreadId,
    previouslyRenderedOrder,
    renderMessages,
    streamingRunId,
    threadId,
    transientHistoryOrder,
    visibleHistory,
    visibleOptimisticMessages,
  ]);
  useEffect(() => {
    // The committed render ledger excludes hidden control copies and the
    // still-unconfirmed optimistic ones (keyed by identity, since the local
    // input now shares its id with the submit instead of an `opt-` prefix):
    // a failed send must never pin a message the server never saw.
    const pendingOptimisticIdentities = new Set(
      (optimisticThreadId === currentViewThreadId
        ? optimisticMessages
        : EMPTY_MESSAGES
      )
        .map(messageIdentity)
        .filter(isNonEmptyString),
    );
    const visibleMergedMessages = mergedMessages.filter((message) => {
      if (isHiddenFromUIMessage(message)) {
        return false;
      }
      const identity = messageIdentity(message);
      return (
        identity === undefined || !pendingOptimisticIdentities.has(identity)
      );
    });
    const previousLedger =
      thread.isLoading &&
      renderedMessageSnapshotRef.current.threadId === threadId
        ? renderedMessageSnapshotRef.current.messages
        : EMPTY_MESSAGES;
    const renderedMessageLedger = mergeRenderedMessageLedger(
      previousLedger,
      visibleMergedMessages,
      pendingSupersededMessageIds,
    );
    renderedMessageSnapshotRef.current = {
      threadId: threadId ?? null,
      messages: renderedMessageLedger,
      order: renderedMessageLedger
        .map(messageIdentity)
        .filter(isNonEmptyString),
    };
  }, [
    mergedMessages,
    optimisticMessages,
    optimisticThreadId,
    currentViewThreadId,
    pendingSupersededMessageIds,
    thread.isLoading,
    threadId,
  ]);
  const answeredApprovalRequestIds = useMemo(
    () =>
      answeredApprovalState.threadId === currentViewThreadId
        ? answeredApprovalState.requestIds
        : new Set<string>(),
    [answeredApprovalState, currentViewThreadId],
  );
  const historyHead = thread.history?.[0];
  const historyRead = getInterruptRead(historyHead, onStreamThreadId);
  const restRead = getInterruptRead(restInterrupts, onStreamThreadId);
  const liveSeq = liveInterruptSnapshotSeqRef.current.seq;
  // A GET started after the last checkpoint or stream event can clear a
  // stale SDK pause, even if a subsequent refetch failed.
  const restInterruptsSupersedesLive =
    !thread.isLoading &&
    !restInterruptsLoading &&
    (restInterruptsUpdatedAt === undefined || restInterruptsUpdatedAt > 0) &&
    !!restRead &&
    restRead.started > Math.max(liveSeq, historyRead?.received ?? 0);

  // Neither endpoint exposes a shared revision. Keep a possible new pause
  // visible until a GET started after both reads settles the disagreement.
  const overlap =
    !thread.isLoading &&
    historyRead &&
    restRead &&
    historyRead.received > liveSeq &&
    restRead.started < historyRead.received &&
    historyRead.started < restRead.received;
  const recheckedHistory = useRef<InterruptRead | undefined>(undefined);
  useEffect(() => {
    if (
      !overlap ||
      !threadId ||
      threadId !== onStreamThreadId ||
      !historyHead ||
      recheckedHistory.current === historyRead ||
      !conflictingApprovals(historyHead, restInterrupts)
    ) {
      return;
    }
    const queryKey = ["thread", "metadata", threadId, Boolean(isMock)];
    // An in-flight GET may itself overlap. Check its accepted snapshot first.
    const cached = queryClient.getQueryState<AgentThread | null>(queryKey);
    if (
      cached?.fetchStatus !== "idle" ||
      cached.data?.interrupts !== restInterrupts
    ) {
      return;
    }
    recheckedHistory.current = historyRead;
    void queryClient.refetchQueries({ queryKey, exact: true, type: "active" });
  }, [
    historyHead,
    historyRead,
    isMock,
    onStreamThreadId,
    overlap,
    queryClient,
    restInterrupts,
    restInterruptsError,
    threadId,
  ]);

  const approvalState = useMemo(
    () =>
      deriveHitlApprovalState({
        liveInterrupt: restInterruptsSupersedesLive
          ? undefined
          : thread.interrupt,
        restInterrupts,
        restInterruptsError:
          restInterruptsError && !restInterruptsSupersedesLive,
        pendingApprovalRun: (runs ?? []).some(
          (run) =>
            run.status === "waiting_for_input" &&
            extractHitlApprovalRequests(run.metadata?.hitl_approval).some(
              (request) => !answeredApprovalRequestIds.has(request.request_id),
            ),
        ),
        historyLoading:
          isHistoryLoading || restInterruptsLoading || thread.isThreadLoading,
        next: restInterruptsSupersedesLive ? [] : (historyHead?.next ?? []),
        answeredRequestIds: answeredApprovalRequestIds,
      }),
    [
      answeredApprovalRequestIds,
      historyHead,
      isHistoryLoading,
      restInterrupts,
      restInterruptsError,
      restInterruptsLoading,
      restInterruptsSupersedesLive,
      runs,
      thread.interrupt,
      thread.isThreadLoading,
    ],
  );

  const displayMessages = useMemo(
    () =>
      hasMoreHistory
        ? groupCheckpointTaskResults(mergedMessages, renderMessages)
        : mergedMessages,
    [hasMoreHistory, mergedMessages, renderMessages],
  );

  // Merge history, live stream, and optimistic messages for display
  // History messages may overlap with thread.messages; thread.messages take precedence
  const mergedThread = {
    ...thread,
    // A previous checkpoint timeout must not hide Stop for a live successor.
    error:
      thread.error instanceof StreamHistoryTimeout ? undefined : thread.error,
    isLoading:
      thread.isLoading ||
      (inputCapability &&
        !!knownActiveRunId &&
        !completedRunIdsRef.current.has(knownActiveRunId)),
    stop: stopThread,
    values: hasVisibleStreamState ? thread.values : EMPTY_THREAD_VALUES,
    messages: displayMessages,
  } as typeof thread;

  return {
    thread: mergedThread,
    isStreamActive: thread.isLoading,
    tokenUsageRun: {
      awaitingStatus: missingRunId ? true : undefined,
      activeRunId:
        onStreamThreadId === threadId && !posting
          ? (unfollowedActiveRunId ??
            (streamLoading ? (observedId ?? undefined) : undefined))
          : undefined,
      // Run Inputs gates the composer, not visibility of a server-side run.
      active:
        onStreamThreadId === threadId &&
        (streamLoading || !!unfollowedActiveRunId),
      settledRunId:
        onStreamThreadId === threadId && !posting && usageRunEnded
          ? (observedId ?? watch?.anonymousFinish)
          : undefined,
    },
    sendMessage,
    regenerateMessage,
    approvalRequests: [
      ...approvalState.requests,
      ...(liveApprovals.data?.requests ?? []),
    ],
    hasPendingApproval:
      approvalState.hasPendingApproval ||
      !!liveApprovals.data?.requests?.length,
    submitHitlApproval,
    waitingForInputRunIds,
    editAndRegenerateMessage,
    isUploading,
    isHistoryLoading,
    isResolvingRun,
    hasMoreHistory,
    loadMoreHistory,
    sendInput,
    runInputs: (inputQuery.data?.items ?? []).map((item) =>
      item.mode === "steer" &&
      (item.status === "pending" || item.status === "applying") &&
      hasAppliedInput(item, thread.values.applied_run_inputs, thread.messages)
        ? { ...item, status: "applied" as const }
        : item,
    ),
    canSendInput: !!inputTarget,
    activeRunId: knownActiveRunId,
    activeRunStartedAt: knownActiveRunStartedAt,
  } as const;
}

type ThreadHistoryOptions = {
  enabled?: boolean;
  pendingSupersededRunIds?: ReadonlySet<string>;
};

export const THREAD_HISTORY_QUERY_POLICY = {
  refetchOnWindowFocus: false,
  staleTime: 5 * 60 * 1_000,
} as const;

export function useThreadHistory(
  threadId: string,
  { enabled = true, pendingSupersededRunIds }: ThreadHistoryOptions = {},
) {
  const historyQuery = useInfiniteQuery<
    ThreadMessagesPageResponse,
    Error,
    InfiniteData<ThreadMessagesPageResponse>,
    ReturnType<typeof threadHistoryQueryKey>,
    number | null
  >({
    ...THREAD_HISTORY_QUERY_POLICY,
    queryKey: threadHistoryQueryKey(threadId),
    enabled: enabled && Boolean(threadId),
    initialPageParam: null,
    queryFn: async ({ pageParam, signal }) => {
      const url = buildThreadMessagesPageUrl(
        getBackendBaseURL(),
        threadId,
        pageParam ?? undefined,
      );
      const response = await fetch(url, {
        method: "GET",
        headers: {
          "Content-Type": "application/json",
        },
        credentials: "include",
        signal,
      });
      if (!response.ok) {
        throw new Error(
          await readResponseErrorMessage(
            response,
            "Failed to load thread history.",
          ),
        );
      }
      return parseThreadMessagesPageResponse(await response.json());
    },
    getNextPageParam: getThreadHistoryNextPageParam,
  });

  const currentMessageRows = useMemo(
    () => flattenThreadHistoryPages(historyQuery.data?.pages ?? []),
    [historyQuery.data?.pages],
  );
  const [retainedHistory, setRetainedHistory] = useState<{
    threadId: string;
    rows: RunMessage[];
  }>({ threadId, rows: EMPTY_RUN_MESSAGES });
  const previousRows =
    retainedHistory.threadId === threadId
      ? retainedHistory.rows
      : EMPTY_RUN_MESSAGES;
  const pages = historyQuery.data?.pages ?? [];
  const isAuthoritativeComplete =
    historyQuery.isSuccess &&
    !historyQuery.isFetching &&
    pages.length > 0 &&
    pages.at(-1)?.has_more === false;
  const messageRows = useMemo(
    () =>
      reconcileThreadHistoryRows(
        previousRows,
        currentMessageRows,
        isAuthoritativeComplete,
      ),
    [currentMessageRows, isAuthoritativeComplete, previousRows],
  );

  useEffect(() => {
    setRetainedHistory((current) => {
      if (current.threadId === threadId && current.rows === messageRows) {
        return current;
      }
      return { threadId, rows: messageRows };
    });
  }, [messageRows, threadId]);

  const messages = useMemo(() => {
    return buildVisibleHistoryMessages(
      messageRows,
      pendingSupersededRunIds ?? new Set<string>(),
    );
  }, [messageRows, pendingSupersededRunIds]);

  useEffect(() => {
    if (historyQuery.error) {
      console.error(historyQuery.error);
      toast.error("Failed to load thread history.");
    }
  }, [historyQuery.error]);

  return {
    messages,
    loading: historyQuery.isLoading || historyQuery.isFetchingNextPage,
    hasMore: Boolean(historyQuery.hasNextPage),
    loadMore: historyQuery.fetchNextPage,
  };
}

export function useThreads(
  params: ThreadSearchParams = DEFAULT_THREAD_SEARCH_PARAMS,
) {
  const apiClient = getAPIClient();
  return useQuery<AgentThread[]>({
    ...buildThreadsSearchQueryOptions(apiClient, params),
  });
}

export const INFINITE_THREADS_PAGE_SIZE = 50;

export const INFINITE_THREADS_QUERY_KEY_PREFIX = [
  "threads",
  "searchInfinite",
] as const;

type InfiniteThreadsParams = Omit<
  NonNullable<Parameters<ThreadsClient["search"]>[0]>,
  "limit" | "offset"
> & { archived?: boolean };

type InfiniteThreadsSearchClient = {
  threads: {
    search: ThreadsClient["search"];
  };
};

/**
 * One loaded page of an infinite thread list. `threads` holds the rows the
 * list shows; `hiddenCount` counts the server rows the page consumed but the
 * client filtered out (sidecar threads). Both live in the page data itself so
 * cache writes and structural sharing, which rebuild pages, keep them.
 */
export type InfiniteThreadsPage = {
  threads: AgentThread[];
  hiddenCount: number;
  /** False once the server returned fewer rows than requested. */
  hasMore: boolean;
};

export type InfiniteThreadsData = InfiniteData<InfiniteThreadsPage, number>;

export async function fetchInfiniteThreadsPage(
  apiClient: InfiniteThreadsSearchClient,
  params: InfiniteThreadsParams,
  pageParam: number,
  pageSize: number = INFINITE_THREADS_PAGE_SIZE,
): Promise<InfiniteThreadsPage> {
  const threads: AgentThread[] = [];
  let offset = pageParam;
  let hasMore = true;

  while (threads.length < pageSize) {
    const currentLimit = pageSize - threads.length;
    const response =
      params.archived === undefined
        ? ((await apiClient.threads.search<AgentThreadState>({
            ...params,
            limit: currentLimit,
            offset,
          })) as AgentThread[])
        : await searchThreadsByArchive({
            ...params,
            archived: params.archived,
            metadata: params.metadata ?? undefined,
            limit: currentLimit,
            offset,
          });

    threads.push(...filterThreadSearchResults(response, params));
    offset += response.length;

    if (response.length < currentLimit) {
      hasMore = false;
      break;
    }
  }

  return {
    threads,
    hiddenCount: offset - pageParam - threads.length,
    hasMore,
  };
}

export function getInfiniteThreadsNextPageParam(
  lastPage: InfiniteThreadsPage,
  allPages: InfiniteThreadsPage[],
): number | undefined {
  if (!lastPage.hasMore) {
    return undefined;
  }
  // Count visible rows from the cache instead of freezing the fetch-time
  // offset: a local delete or insert changes the server list the same way.
  return allPages.reduce(
    (offset, page) => offset + page.threads.length + page.hiddenCount,
    0,
  );
}

/** List components read plain thread pages; pagination state stays cached. */
function selectInfiniteThreads(
  data: InfiniteThreadsData,
): InfiniteData<AgentThread[], number> {
  return {
    pages: data.pages.map((page) => page.threads),
    pageParams: data.pageParams,
  };
}

function updateInfiniteThreadsPages(
  oldData: InfiniteThreadsData | undefined,
  update: (threads: AgentThread[]) => AgentThread[],
): InfiniteThreadsData | undefined {
  if (!oldData) {
    return oldData;
  }
  return {
    ...oldData,
    pages: oldData.pages.map((page) => ({
      ...page,
      threads: update(page.threads),
    })),
  };
}

export function mapInfiniteThreadsCache(
  oldData: InfiniteThreadsData | undefined,
  mapper: (thread: AgentThread) => AgentThread,
): InfiniteThreadsData | undefined {
  return updateInfiniteThreadsPages(oldData, (threads) => threads.map(mapper));
}

export function filterInfiniteThreadsCache(
  oldData: InfiniteThreadsData | undefined,
  predicate: (thread: AgentThread) => boolean,
): InfiniteThreadsData | undefined {
  return updateInfiniteThreadsPages(oldData, (threads) =>
    threads.filter(predicate),
  );
}

function mergeThreadMetadata(
  thread: AgentThread,
  metadata: ThreadMetadataPatch,
): AgentThread {
  return {
    ...thread,
    metadata: {
      ...(thread.metadata ?? {}),
      ...metadata,
    },
  };
}

function mergeThreadTitle(thread: AgentThread, title: string): AgentThread {
  return {
    ...thread,
    values: {
      ...thread.values,
      title,
    },
  };
}

function getThreadSnapshotCacheFilters(threadId: string) {
  return {
    search: {
      queryKey: ["threads", "search"],
      exact: false,
    },
    infiniteSearch: {
      queryKey: INFINITE_THREADS_QUERY_KEY_PREFIX,
      exact: false,
    },
    metadata: {
      queryKey: ["thread", "metadata", threadId],
      exact: false,
    },
  } as const;
}

function setThreadInCaches(
  queryClient: QueryClient,
  threadId: string,
  mapper: (thread: AgentThread) => AgentThread,
): void {
  const filters = getThreadSnapshotCacheFilters(threadId);

  queryClient.setQueriesData(
    filters.search,
    (oldData: Array<AgentThread> | undefined) => {
      if (!oldData) {
        return oldData;
      }
      return oldData.map((thread) =>
        thread.thread_id === threadId ? mapper(thread) : thread,
      );
    },
  );
  queryClient.setQueriesData(
    filters.infiniteSearch,
    (oldData: InfiniteThreadsData | undefined) =>
      mapInfiniteThreadsCache(oldData, (thread) =>
        thread.thread_id === threadId ? mapper(thread) : thread,
      ),
  );
  queryClient.setQueriesData(
    filters.metadata,
    (oldData: AgentThread | null | undefined) =>
      oldData ? mapper(oldData) : oldData,
  );
}

export function setThreadMetadataInCaches(
  queryClient: QueryClient,
  threadId: string,
  metadata: ThreadMetadataPatch,
) {
  setThreadInCaches(queryClient, threadId, (thread) =>
    mergeThreadMetadata(thread, metadata),
  );
}

export function setThreadTitleInCaches(
  queryClient: QueryClient,
  threadId: string,
  title: string,
): void {
  setThreadInCaches(queryClient, threadId, (thread) =>
    mergeThreadTitle(thread, title),
  );
}

export function useInfiniteThreads(
  params: InfiniteThreadsParams = {
    sortBy: "updated_at",
    sortOrder: "desc",
    select: ["thread_id", "updated_at", "values", "metadata"],
  },
  {
    enabled = true,
    watchExecution = false,
  }: { enabled?: boolean; watchExecution?: boolean } = {},
) {
  const apiClient = getAPIClient();
  return useInfiniteQuery<
    InfiniteThreadsPage,
    Error,
    InfiniteData<AgentThread[], number>,
    readonly unknown[],
    number
  >({
    queryKey: [...INFINITE_THREADS_QUERY_KEY_PREFIX, params],
    initialPageParam: 0,
    queryFn: async ({ pageParam }) =>
      fetchInfiniteThreadsPage(
        apiClient,
        params,
        pageParam,
        INFINITE_THREADS_PAGE_SIZE,
      ),
    getNextPageParam: (lastPage, allPages) =>
      getInfiniteThreadsNextPageParam(lastPage, allPages),
    select: selectInfiniteThreads,
    // The workspace sidebar outlives the stream when the user opens another
    // chat. Refresh its shared list, not one runs endpoint per sidebar row.
    refetchInterval: (query) =>
      watchExecution &&
      query.state.data?.pages.some((page) =>
        page.threads.some(
          ({ execution_status }) =>
            execution_status === "running" || execution_status === "queued",
        ),
      )
        ? THREAD_SEARCH_REFETCH_INTERVAL_MS
        : false,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: watchExecution,
    enabled,
  });
}

export function useThreadRuns(
  threadId?: string,
  {
    enabled = true,
    refetchInterval = false,
  }: { enabled?: boolean; refetchInterval?: number | false } = {},
) {
  const apiClient = getAPIClient();
  return useQuery<AppRun[]>({
    queryKey: ["thread", threadId],
    queryFn: async ({ signal }) => {
      if (!threadId) {
        return [];
      }
      const response = await apiClient.runs.list(threadId, { signal });
      return response as AppRun[];
    },
    // Successful list reads are distinct evidence even for identical JSON.
    // Failed and pending reads retain the prior snapshot.
    structuralSharing: false,
    enabled: enabled && Boolean(threadId),
    refetchInterval,
    refetchOnWindowFocus: false,
    retry: false,
  });
}

export function useThreadMetadata(
  threadId?: string | null,
  {
    enabled = true,
    isMock = false,
  }: { enabled?: boolean; isMock?: boolean } = {},
) {
  const apiClient = getAPIClient(isMock);
  return useQuery<AgentThread | null>({
    queryKey: ["thread", "metadata", threadId, isMock],
    // Equal JSON from a later GET must carry its own read interval.
    structuralSharing: false,
    queryFn: async ({ signal }) => {
      if (!threadId) {
        return null;
      }
      const started = nextThreadInterruptSeq();
      try {
        const response = (await apiClient.threads.get(threadId, {
          signal,
        })) as AgentThread;
        if (!response.interrupts || signal.aborted) return response;
        const interrupts = { ...response.interrupts };
        interruptReads.set(interrupts, {
          threadId,
          started,
          received: nextThreadInterruptSeq(),
        });
        return { ...response, interrupts };
      } catch (error) {
        if (isThreadMissingError(error)) {
          return null;
        }
        throw error;
      }
    },
    enabled: enabled && Boolean(threadId),
    retry: false,
    refetchOnWindowFocus: false,
  });
}

const TOKEN_USAGE_RECHECK_MS = 3000;

// A live read can fail before the stream disconnects. Keep that fact on the
// query error, which survives mode changes and is cleared on success.
class LiveUsageReadError extends Error {}

export function useThreadTokenUsage(
  threadId?: string | null,
  {
    tracking = true,
    active = false,
    activeRunId,
    awaitingStatus = false,
    settledRunId,
  }: {
    tracking?: boolean;
    active?: boolean;
    activeRunId?: string;
    awaitingStatus?: boolean;
    // A local symbol distinguishes finishes with no SDK run ID.
    settledRunId?: string | symbol;
  } = {},
) {
  const client = useQueryClient();
  const live = tracking && active;
  const previous = useRef({
    threadId,
    active,
    activeRunId,
    live,
    tracking,
    settledRunId,
  });
  const recheck = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const cancelRecheck = useCallback(() => {
    clearTimeout(recheck.current);
    recheck.current = undefined;
  }, []);
  useEffect(() => cancelRecheck, [cancelRecheck, client, threadId, tracking]);
  const query = useQuery<ThreadTokenUsageResponse | null>({
    queryKey: threadTokenUsageQueryKey(threadId),
    queryFn: async ({ signal }) => {
      if (!threadId) return null;
      const key = threadTokenUsageQueryKey(threadId);
      // Context refresh can replace a request without an idle render. Bound
      // each read separately, including ordinary reads that a final batch
      // update may be waiting on after the parent run has already ended.
      const controller = new AbortController();
      let timer: ReturnType<typeof setTimeout> | undefined;
      const deadline = new Promise<never>((_, reject) => {
        timer = setTimeout(() => {
          reject(new Error("Thread usage request timed out"));
          controller.abort();
        }, POLLING_READ_TIMEOUT_MS);
      });
      const clearDeadline = () => clearTimeout(timer);
      signal.addEventListener("abort", clearDeadline, { once: true });
      let usage: ThreadTokenUsageResponse | null;
      try {
        // The timeout must release the query even if a transport ignores abort.
        usage = await Promise.race([
          fetchThreadTokenUsage(threadId, {
            includeActive: live,
            signal: combineAbortSignals(signal, controller.signal),
          }),
          deadline,
        ]);
      } catch (error) {
        if (signal.aborted) throw error;
        if (
          live ||
          client.getQueryState(key)?.error instanceof LiveUsageReadError
        )
          throw new LiveUsageReadError("Live usage unavailable", {
            cause: error,
          });
        throw error;
      } finally {
        clearDeadline();
        signal.removeEventListener("abort", clearDeadline);
      }
      const cached = client.getQueryData<ThreadTokenUsageResponse | null>(key);
      // Retain the whole snapshot, including its input/output breakdown.
      // The final recheck may legitimately correct a provisional total down.
      if (
        (live || recheck.current !== undefined) &&
        cached &&
        usage &&
        usage.total_tokens < cached.total_tokens
      ) {
        return cached;
      }
      return usage;
    },
    refetchInterval: live ? 5000 : false,
    enabled: Boolean(threadId),
    retry: false,
    refetchOnWindowFocus: false,
    placeholderData: (previous) =>
      retainThreadTokenUsagePlaceholder(previous, threadId),
  });
  useEffect(() => {
    const last = previous.current;
    const sameThread = last.threadId === threadId;
    // The SDK can call onFinish before clearing isLoading.
    previous.current = {
      threadId,
      active,
      activeRunId:
        sameThread && live ? (activeRunId ?? last.activeRunId) : activeRunId,
      live,
      tracking,
      settledRunId: sameThread && active ? last.settledRunId : settledRunId,
    };
    if (!threadId) return;
    const finished =
      !active &&
      settledRunId !== undefined &&
      // useModels reports false until its first response. If the run ended
      // during that window, reconcile once tracking actually becomes enabled.
      (!sameThread ||
        (!last.tracking && tracking) ||
        settledRunId !== last.settledRunId);
    // An attempted POST can fail before admission. Keep the original
    // deadline until a successor is identified or a new finish replaces it.
    if (activeRunId || awaitingStatus || finished) cancelRecheck();
    const handoff =
      live &&
      last.live &&
      last.activeRunId &&
      activeRunId &&
      last.activeRunId !== activeRunId;
    if (!finished && (!sameThread || (last.live === live && !handoff))) return;

    const filters = { queryKey: threadTokenUsageQueryKey(threadId) };
    // Invalidation alone can reuse a pending first fetch from the old mode.
    if (sameThread) void client.cancelQueries(filters);
    // While a disconnected run is unconfirmed, wait for its status. A
    // rejected submit can also return to the previous settled run: restore
    // its ordinary read without scheduling a second completion.
    if (!finished && !live && tracking && awaitingStatus) return;
    // Binding a new thread already triggered the first read.
    if (sameThread) void client.invalidateQueries(filters);
    if (!finished || !tracking) return;

    // An equal or higher read can still omit the last model call. Give every
    // confirmed end one later read, independent of the stop/sidebar timer.
    recheck.current = setTimeout(() => {
      recheck.current = undefined;
      // A still-pending submission owns the live read. If rejected after
      // this deadline, the transition back to idle already reads again.
      if (previous.current.live) return;
      void client.cancelQueries(filters);
      void client.invalidateQueries(filters);
    }, TOKEN_USAGE_RECHECK_MS);
  }, [
    active,
    activeRunId,
    awaitingStatus,
    cancelRecheck,
    client,
    live,
    settledRunId,
    threadId,
    tracking,
  ]);
  // A failed refresh leaves the last successful snapshot in the cache.
  // Keep its context window visible, but let messages supply the header
  // total until a successful read, even if the stream disconnects meanwhile.
  return {
    ...query,
    headerUsage:
      query.error instanceof LiveUsageReadError
        ? null
        : threadTokenUsageToTokenUsage(query.data),
  };
}

export function useBranchThread() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      threadId,
      messageId,
      messageIds,
      title,
    }: {
      threadId: string;
      messageId: string;
      messageIds?: string[];
      title?: string;
    }) => branchThreadFromTurn(threadId, { messageId, messageIds, title }),
    onSuccess(response, { threadId }) {
      void queryClient.invalidateQueries({
        queryKey: ["thread", "metadata", response.thread_id],
      });
      void queryClient.invalidateQueries({
        queryKey: ["thread", "metadata", threadId],
      });
      void queryClient.invalidateQueries({ queryKey: ["threads", "search"] });
      void queryClient.invalidateQueries({
        queryKey: INFINITE_THREADS_QUERY_KEY_PREFIX,
      });
    },
  });
}

export function usePinThread() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      threadId,
      pinned,
    }: {
      threadId: string;
      pinned: boolean;
    }) =>
      patchThreadMetadata(threadId, {
        [THREAD_PINNED_METADATA_KEY]: pinned,
      }),
    onSuccess(_response, { threadId, pinned }) {
      setThreadMetadataInCaches(queryClient, threadId, {
        [THREAD_PINNED_METADATA_KEY]: pinned,
      });
    },
    onSettled() {
      void queryClient.invalidateQueries({ queryKey: ["threads", "search"] });
      void queryClient.invalidateQueries({
        queryKey: INFINITE_THREADS_QUERY_KEY_PREFIX,
      });
      // Pin changes the ordering the project page thread list shows
      // ([...PROJECTS_QUERY_KEY, "threads", id, ...]); without this, cached
      // pages keep the old order and pagination can duplicate or skip
      // entries across the refetch boundary.
      void queryClient.invalidateQueries({
        queryKey: [...PROJECTS_QUERY_KEY, "threads"],
      });
    },
  });
}

export function useMoveThreadToProject(options?: {
  onError?: (
    error: Error,
    variables: { threadId: string; projectId: string | null },
  ) => void;
}) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      threadId,
      projectId,
    }: {
      threadId: string;
      projectId: string | null;
    }) => moveThreadToProject(threadId, projectId),
    // Hook-level error handler: survives the caller's dropdown unmounting,
    // unlike a per-mutate `onError` passed from inside a closing menu.
    onError: options?.onError,
    async onSuccess(_response, { threadId, projectId }) {
      // An older GET must not overwrite the confirmed affiliation. Match all
      // metadata variants, including an initial read with no cached snapshot.
      await queryClient.cancelQueries({
        queryKey: ["thread", "metadata", threadId],
      });
      setThreadMetadataInCaches(queryClient, threadId, {
        [THREAD_PROJECT_METADATA_KEY]: projectId,
      });
      await queryClient.invalidateQueries({
        queryKey: ["thread", "metadata", threadId],
      });
    },
    onSettled() {
      void queryClient.invalidateQueries({ queryKey: ["threads", "search"] });
      void queryClient.invalidateQueries({
        queryKey: INFINITE_THREADS_QUERY_KEY_PREFIX,
      });
      // Moving a thread changes membership of project thread lists
      // ([...PROJECTS_QUERY_KEY, "threads", id, ...]).
      void queryClient.invalidateQueries({
        queryKey: [...PROJECTS_QUERY_KEY, "threads"],
      });
    },
  });
}

export function useRunDetail(threadId: string, runId: string) {
  const apiClient = getAPIClient();
  return useQuery<AppRun>({
    queryKey: ["thread", threadId, "run", runId],
    queryFn: async () => {
      const response = await apiClient.runs.get(threadId, runId);
      return response as AppRun;
    },
    refetchOnWindowFocus: false,
  });
}

async function deleteLocalThreadData(threadId: string) {
  const response = await fetch(
    `${getBackendBaseURL()}/api/threads/${encodeURIComponent(threadId)}`,
    {
      method: "DELETE",
    },
  );

  // A 404 means the thread is already gone — the desired end state. The prior
  // `apiClient.threads.delete` call hits the same gateway handler (nginx
  // rewrites /api/langgraph/threads/* to /api/threads/*) and removes the
  // thread_meta row, so this second delete's ownership guard 404s. Treat it as
  // success to keep the delete idempotent.
  if (!response.ok && response.status !== 404) {
    const error = await response
      .json()
      .catch(() => ({ detail: "Failed to delete local thread data." }));
    throw new Error(error.detail ?? "Failed to delete local thread data.");
  }
}

async function deleteThreadEverywhere(
  apiClient: ThreadDeleteClient,
  threadId: string,
) {
  try {
    await apiClient.threads.delete(threadId);
  } catch (error) {
    // A previous attempt may have deleted the remote thread before local
    // cleanup failed. Only 404 is success here; authorization failures are not.
    if (getHttpStatus(error) !== 404) throw error;
  }
  await deleteLocalThreadData(threadId);
}

export async function findSidecarThreadIdsForParent(
  apiClient: ThreadSidecarSearchClient,
  parentThreadId: string,
) {
  const threadIds: string[] = [];
  const limit = 100;
  let offset = 0;

  while (true) {
    const response = await apiClient.threads.search({
      metadata: {
        [SIDECAR_METADATA_KEY]: true,
        parent_thread_id: parentThreadId,
      },
      limit,
      offset,
      sortBy: "updated_at",
      sortOrder: "desc",
      select: ["thread_id", "metadata"],
    });

    for (const thread of response) {
      if (
        isSidecarThread(thread) &&
        thread.metadata?.parent_thread_id === parentThreadId
      ) {
        threadIds.push(thread.thread_id);
      }
    }

    if (response.length < limit) {
      break;
    }
    offset += response.length;
  }

  return threadIds;
}

async function deleteSidecarThreadsForParent(
  apiClient: ThreadDeleteClient,
  parentThreadId: string,
) {
  let sidecarThreadIds: string[];
  try {
    sidecarThreadIds = await findSidecarThreadIdsForParent(
      apiClient,
      parentThreadId,
    );
  } catch (err) {
    console.warn(
      `Failed to look up sidecar threads for parent ${parentThreadId}; skipping cascade cleanup. Orphaned sidecar threads may remain.`,
      err,
    );
    return [];
  }

  const results = await Promise.allSettled(
    sidecarThreadIds.map((threadId) =>
      deleteThreadEverywhere(apiClient, threadId),
    ),
  );

  const failedDeletions = results
    .map((result, index) =>
      result.status === "rejected"
        ? { threadId: sidecarThreadIds[index], reason: result.reason }
        : null,
    )
    .filter((entry): entry is { threadId: string; reason: unknown } =>
      Boolean(entry),
    );

  if (failedDeletions.length > 0) {
    console.warn(
      `Failed to delete ${failedDeletions.length} sidecar thread(s) for parent ${parentThreadId}; orphaned sidecar threads may remain.`,
      failedDeletions,
    );
  }

  return sidecarThreadIds.filter((_, index) => {
    return results[index]?.status === "fulfilled";
  });
}

export function useDeleteThread() {
  const queryClient = useQueryClient();
  const apiClient = getAPIClient() as ThreadDeleteClient;
  return useMutation({
    mutationFn: async ({
      threadId,
      onDeleted,
    }: {
      threadId: string;
      onDeleted?: () => void;
    }) => {
      const deletedSidecarThreadIds = await deleteSidecarThreadsForParent(
        apiClient,
        threadId,
      );
      await deleteThreadEverywhere(apiClient, threadId);
      onDeleted?.();
      return deletedSidecarThreadIds;
    },
    onSuccess(deletedSidecarThreadIds, { threadId }) {
      const deletedThreadIds = new Set([threadId, ...deletedSidecarThreadIds]);
      queryClient.setQueriesData(
        {
          queryKey: ["threads", "search"],
          exact: false,
        },
        (oldData: Array<AgentThread> | undefined) => {
          if (oldData == null) {
            return oldData;
          }
          return oldData.filter((t) => !deletedThreadIds.has(t.thread_id));
        },
      );
      queryClient.setQueriesData(
        {
          queryKey: INFINITE_THREADS_QUERY_KEY_PREFIX,
          exact: false,
        },
        (oldData: InfiniteThreadsData | undefined) =>
          filterInfiniteThreadsCache(
            oldData,
            (t) => !deletedThreadIds.has(t.thread_id),
          ),
      );
    },

    onSettled() {
      void queryClient.invalidateQueries({ queryKey: ["threads", "search"] });
      void queryClient.invalidateQueries({
        queryKey: INFINITE_THREADS_QUERY_KEY_PREFIX,
      });
      // Deleting a thread changes membership of project thread lists
      // ([...PROJECTS_QUERY_KEY, "threads", id, ...]).
      void queryClient.invalidateQueries({
        queryKey: [...PROJECTS_QUERY_KEY, "threads"],
      });
    },
  });
}

export function useRenameThread() {
  const queryClient = useQueryClient();
  const apiClient = getAPIClient();
  return useMutation({
    mutationFn: async ({
      threadId,
      title,
    }: {
      threadId: string;
      title: string;
    }) => {
      await apiClient.threads.updateState(threadId, {
        values: { title },
      });
    },
    async onSuccess(_, { threadId, title }) {
      const filters: QueryFilters[] = Object.values(
        getThreadSnapshotCacheFilters(threadId),
      );

      // Prevent pre-rename snapshot requests from restoring the stale title.
      await Promise.all(
        filters.map((filter) => queryClient.cancelQueries(filter)),
      );
      setThreadTitleInCaches(queryClient, threadId, title);
      for (const filter of filters) {
        void queryClient.invalidateQueries(filter);
      }
      // The project page thread list is REST-shaped, not covered by
      // setThreadTitleInCaches; invalidate it so renamed titles refresh.
      void queryClient.invalidateQueries({
        queryKey: [...PROJECTS_QUERY_KEY, "threads"],
      });
    },
  });
}
