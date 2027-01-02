import type { Message } from "@langchain/langgraph-sdk";
import type { BaseStream } from "@langchain/langgraph-sdk/react";
import {
  ChevronUpIcon,
  GitBranchPlusIcon,
  Loader2Icon,
  MessageCircleIcon,
  MessageSquarePlusIcon,
  RefreshCcwIcon,
  ShieldCheckIcon,
} from "lucide-react";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ComponentProps,
  type MouseEvent,
  type ReactNode,
} from "react";
import { toast } from "sonner";

import {
  Conversation,
  ConversationContent,
  type ConversationProps,
  ConversationScrollButton,
} from "@/components/ai-elements/conversation";
import { Button } from "@/components/ui/button";
import { KnowledgeSourcesProvider } from "@/components/workspace/citations/knowledge-source";
import {
  areStringArraysEqual,
  collectThreadArtifactPaths,
  extractArtifactsFromThread,
} from "@/core/artifacts/utils";
import {
  createKnowledgeSourceReader,
  type RetrievalSource,
} from "@/core/citations/sources";
import {
  countComputerToolActivity,
  extractComputerTakeoverRequests,
} from "@/core/computer/takeover";
import { type WorkerReferencePayload } from "@/core/coordination/references";
import { useI18n } from "@/core/i18n/hooks";
import { getArtifactArchiveCandidatesByGroupIndex } from "@/core/messages/artifact-archive";
import { getIntermediateOutputVersionsByRun } from "@/core/messages/artifact-presentation";
import {
  buildConversationChapters,
  CONVERSATION_OUTLINE_MIN_TURNS,
} from "@/core/messages/conversation-outline";
import {
  deriveAssistantTurnUsageState,
  deriveStableMessageGroups,
  type AssistantTurnUsageState,
} from "@/core/messages/derived-state";
import {
  deriveHumanInputThreadState,
  extractHumanInputRequest,
  shouldClearPendingHumanInputOnThreadError,
  type HitlApprovalRequest,
  type HitlApprovalResponse,
  type HumanInputRequest,
  type HumanInputResponse,
} from "@/core/messages/human-input";
import {
  getMessageRunId,
  getRunDurationDisplaysByGroupIndex,
  type RunDurationDisplay,
} from "@/core/messages/run-duration";
import {
  buildTokenDebugSteps,
  type TokenDebugStep,
  type TokenUsageInlineMode,
} from "@/core/messages/usage-model";
import {
  areStreamMetadataSnapshotsEqual,
  extractContentFromMessage,
  extractPresentFilesFromMessage,
  extractReasoningContentFromMessage,
  getAssistantTurnCopyData,
  getBranchableAssistantGroupIds,
  getLatestEditableTurn,
  getStreamMetadataSnapshot,
  getStreamingMessageLookup,
  hasContent,
  hasPresentFiles,
  hasReasoning,
  hasVisibleProcessingSteps,
  isAssistantMessageGroupStreaming,
  isHiddenFromUIMessage,
  type MessageGroup as ThreadMessageGroup,
  type StreamMetadataSnapshot,
} from "@/core/messages/utils";
import { getWorkspaceChangeAnchorGroupIndices } from "@/core/messages/workspace-change-anchor";
import {
  placeTaskEvents,
  type ScheduledTaskEvent,
} from "@/core/scheduled-tasks/events";
import {
  buildMessageSidecarContext,
  type SidecarContext,
} from "@/core/sidecar";
import {
  getSkillUsageByGroupIndex,
  type SkillUsage,
} from "@/core/skills/usage";
import { isStaticWebsiteOnly } from "@/core/static-mode";
import { useUpdateSubtask } from "@/core/tasks/context";
import { collectRenderedSubtasks } from "@/core/tasks/subtask-render";
import type { AgentThreadState } from "@/core/threads";
import { LOCAL_HUMAN_MESSAGE_ID_PREFIX } from "@/core/threads/hooks";
import { cn } from "@/lib/utils";

import { ArtifactFileList } from "../artifacts/artifact-file-list";
import { useMaybeBrowserView } from "../browser-view";
import {
  ComputerSessionPanel,
  ComputerViewProvider,
  useComputerHeldByYou,
} from "../computer";
import { BackgroundTaskReceiptCard } from "../coordination/background-task-receipt";
import { CopyButton } from "../copy-button";
import { useMaybeSidecar } from "../sidecar/context";
import { SkillUsageMenu } from "../skill-usage/skill-usage-menu";
import { Tooltip } from "../tooltip";

import { ComputerTakeoverCard } from "./computer-takeover-card";
import { ConversationOutline } from "./conversation-outline";
import {
  HumanInputCard,
  ToolApprovalCard,
  type HumanInputSubmitResult,
} from "./human-input-card";
import { MarkdownContent } from "./markdown-content";
import {
  createMarkdownLinkComponent,
  MessageArtifactPathsContext,
} from "./markdown-link";
import { MessageGroup, getMessageGroupReasoningMessage } from "./message-group";
import { MessageListItem } from "./message-list-item";
import {
  MessageTokenUsageDebugList,
  MessageTokenUsageList,
} from "./message-token-usage";
import { RunActivity, RunDuration } from "./run-duration";
import { ScheduledRunPrompt } from "./scheduled-run-prompt";
import { ScheduledTaskCard } from "./scheduled-task-card";
import { ScheduledTaskEventLine } from "./scheduled-task-event-line";
import { MessageListSkeleton } from "./skeleton";
import { SubtaskCard } from "./subtask-card";
import {
  VirtualMessageList,
  type VirtualMessageListHandle,
} from "./virtual-message-list";

const EMPTY_TOKEN_DEBUG_STEPS: TokenDebugStep[] = [];
const EMPTY_ARTIFACT_PATHS: readonly string[] = [];

type SettledStreamMetadataState = {
  threadId: string;
  snapshot: StreamMetadataSnapshot;
};

function useStableArtifactPaths(paths: readonly string[] | undefined) {
  const previousPathsRef = useRef<readonly string[]>(EMPTY_ARTIFACT_PATHS);
  return useMemo(() => {
    const nextPaths = paths ?? EMPTY_ARTIFACT_PATHS;
    const previousPaths = previousPathsRef.current;
    if (areStringArraysEqual(previousPaths, nextPaths)) {
      return previousPaths;
    }
    previousPathsRef.current = nextPaths;
    return nextPaths;
  }, [paths]);
}

function useStableMessageGroups(
  messages: Message[],
  isLoading: boolean,
): ThreadMessageGroup[] {
  const previousGroupsRef = useRef<ThreadMessageGroup[]>([]);
  const previousIsLoadingRef = useRef(false);
  return useMemo(() => {
    const previousGroups = previousGroupsRef.current;
    const stableGroups = deriveStableMessageGroups(
      messages,
      isLoading,
      previousGroups,
      previousIsLoadingRef.current,
    );
    previousGroupsRef.current = stableGroups;
    previousIsLoadingRef.current = isLoading;
    return stableGroups;
  }, [isLoading, messages]);
}

export const MESSAGE_LIST_DEFAULT_PADDING_BOTTOM = 24;

function getRenderedReasoningMessages(group: ThreadMessageGroup): Message[] {
  if (group.type === "assistant") {
    return group.messages.filter((message) =>
      extractReasoningContentFromMessage(message),
    );
  }
  if (group.type === "assistant:subagent") {
    return group.messages.filter(
      (message) =>
        hasReasoning(message) &&
        getMessageGroupReasoningMessage([message]) === message,
    );
  }
  if (group.type === "assistant:processing") {
    const message = getMessageGroupReasoningMessage(group.messages);
    return message ? [message] : [];
  }
  return [];
}

const LOAD_MORE_HISTORY_THROTTLE_MS = 1200;

const SELECTION_TOOLBAR_MARGIN = 8;
// Approximate rendered height of the pill (p-1 padding + h-8 button). Used only
// to decide whether the toolbar fits above the selection; exact height isn't
// needed because we flip below when space is tight.
const SELECTION_TOOLBAR_ESTIMATED_HEIGHT = 48;

type SelectionToolbarState = {
  context: SidecarContext;
  x: number;
  y: number;
  placement: "top" | "bottom";
};

function LoadMoreHistoryIndicator({
  isLoading,
  hasMore,
  loadMore,
}: {
  isLoading?: boolean;
  hasMore?: boolean;
  loadMore?: () => void;
}) {
  const { t } = useI18n();
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const timeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastLoadRef = useRef(0);

  const throttledLoadMore = useCallback(() => {
    if (!hasMore || isLoading) {
      return;
    }

    const now = Date.now();
    const remaining =
      LOAD_MORE_HISTORY_THROTTLE_MS - (now - lastLoadRef.current);

    if (remaining <= 0) {
      lastLoadRef.current = now;
      loadMore?.();
      return;
    }

    if (timeoutRef.current) {
      return;
    }

    timeoutRef.current = setTimeout(() => {
      timeoutRef.current = null;
      if (!hasMore || isLoading) {
        return;
      }
      lastLoadRef.current = Date.now();
      loadMore?.();
    }, remaining);
  }, [hasMore, isLoading, loadMore]);

  useEffect(() => {
    const element = sentinelRef.current;
    if (!element || !hasMore) {
      return;
    }

    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry?.isIntersecting) {
          throttledLoadMore();
        }
      },
      {
        rootMargin: "120px 0px 0px 0px",
      },
    );

    observer.observe(element);

    return () => {
      observer.disconnect();
    };
  }, [hasMore, throttledLoadMore]);

  useEffect(() => {
    return () => {
      if (timeoutRef.current) {
        clearTimeout(timeoutRef.current);
      }
    };
  }, []);

  if (!hasMore && !isLoading) {
    return null;
  }

  return (
    <div ref={sentinelRef} className="flex w-full justify-center">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="text-muted-foreground hover:text-foreground rounded-full px-3"
        disabled={(isLoading ?? false) || !hasMore}
        onClick={throttledLoadMore}
      >
        {isLoading ? (
          <>
            <Loader2Icon className="mr-2 size-4 animate-spin" />
            {t.common.loading}
          </>
        ) : (
          <>
            <ChevronUpIcon className="mr-2 size-4" />
            {t.common.loadMore}
          </>
        )}
      </Button>
    </div>
  );
}

/**
 * The conversation of one thread. It owns the thread's desktop session view so
 * the takeover cards and the live panel share one stream connection.
 */
export function MessageList(props: ComponentProps<typeof MessageListContent>) {
  const messages = props.thread.messages;
  const computerToolActivity = useMemo(
    () => countComputerToolActivity(messages),
    [messages],
  );
  // Only the primary surface attaches to the desktop: the Gateway allows one
  // viewer per session, and the sidecar shows a different thread. A thread
  // without Computer Use activity sends no status request.
  const computerViewEnabled =
    !props.sidecarSurface && !isStaticWebsiteOnly() && computerToolActivity > 0;
  return (
    <ComputerViewProvider
      activityKey={computerToolActivity}
      enabled={computerViewEnabled}
      threadId={props.threadId}
    >
      <MessageListContent {...props} />
    </ComputerViewProvider>
  );
}

/**
 * The jump-to-bottom button floats over the conversation. While this browser
 * controls the desktop it would sit on top of the live frame and swallow
 * clicks meant for the desktop, so it steps aside until control is released.
 */
function MessageListScrollButton(
  props: ComponentProps<typeof ConversationScrollButton>,
) {
  const heldByYou = useComputerHeldByYou();
  return heldByYou ? null : <ConversationScrollButton {...props} />;
}

function MessageListContent({
  archiveDownloadsEnabled = true,
  className,
  testId,
  threadId,
  thread,
  paddingBottom = MESSAGE_LIST_DEFAULT_PADDING_BOTTOM,
  tokenUsageInlineMode = "off",
  hasMoreHistory,
  loadMoreHistory,
  isHistoryLoading,
  onRegenerateMessage,
  onEditAndRegenerateMessage,
  onSubmitHumanInput,
  allowFileUploads = false,
  activeHumanInputRequestId,
  approvalRequests = [],
  approvalExecutionId,
  approvalMetadataLoading = false,
  approvalMetadataError = false,
  onReloadApprovalMetadata,
  waitingForInputRunIds = new Set<string>(),
  onSubmitApproval,
  onBranchTurn,
  canRegenerate = false,
  activeRunId,
  activeRunStartedAt = null,
  canEdit = false,
  editLockedByGoal = false,
  canBranch = false,
  enableSidecarActions = true,
  enableConversationQuotes = true,
  enableConversationOutline = false,
  sidecarSurface = false,
  initialScroll = "smooth",
  resizeScroll = "smooth",
  scheduledTaskEvents,
}: {
  archiveDownloadsEnabled?: boolean;
  className?: string;
  testId?: string;
  threadId: string;
  thread: BaseStream<AgentThreadState>;
  paddingBottom?: number;
  tokenUsageInlineMode?: TokenUsageInlineMode;
  hasMoreHistory?: boolean;
  loadMoreHistory?: () => void;
  isHistoryLoading?: boolean;
  onRegenerateMessage?: (
    messageId: string,
    supersededMessageIds: string[],
  ) => boolean | void | Promise<boolean | void>;
  onEditAndRegenerateMessage?: (
    messageId: string,
    replacementText: string,
    workerReferences?: WorkerReferencePayload[],
  ) => boolean | Promise<boolean>;
  activeHumanInputRequestId?: string;
  allowFileUploads?: boolean;
  onSubmitHumanInput?: (
    request: HumanInputRequest,
    response: HumanInputResponse,
  ) => HumanInputSubmitResult | Promise<HumanInputSubmitResult>;
  approvalRequests?: readonly HitlApprovalRequest[];
  approvalExecutionId?: string;
  approvalMetadataLoading?: boolean;
  approvalMetadataError?: boolean;
  onReloadApprovalMetadata?: () => unknown;
  waitingForInputRunIds?: ReadonlySet<string>;
  onSubmitApproval?: (
    request: HitlApprovalRequest,
    responses: HitlApprovalResponse[],
  ) => HumanInputSubmitResult | Promise<HumanInputSubmitResult>;
  onBranchTurn?: (
    messageId: string,
    messageIds: string[],
  ) => void | Promise<void>;
  canRegenerate?: boolean;
  activeRunId?: string;
  /** Server start (epoch ms) of the active run, when known. */
  activeRunStartedAt?: number | null;
  canEdit?: boolean;
  /** Edit would be allowed but for an active goal: show the pencil locked. */
  editLockedByGoal?: boolean;
  canBranch?: boolean;
  enableSidecarActions?: boolean;
  enableConversationQuotes?: boolean;
  enableConversationOutline?: boolean;
  sidecarSurface?: boolean;
  initialScroll?: ConversationProps["initial"];
  resizeScroll?: ConversationProps["resize"];
  /** Lifecycle events of schedules created in this chat, one line each. */
  scheduledTaskEvents?: readonly ScheduledTaskEvent[];
}) {
  const { t } = useI18n();
  const sidecar = useMaybeSidecar();
  const [selectionToolbar, setSelectionToolbar] =
    useState<SelectionToolbarState | null>(null);
  const messages = thread.messages;
  const previousKnowledgeSnapshotsRef = useRef(
    new Map<string | Message, RetrievalSource[]>(),
  );
  const readMessageKnowledgeSources = useMemo(createKnowledgeSourceReader, []);
  const knowledgeSourcesByMessage = useMemo(() => {
    const byMessage = new Map<Message, RetrievalSource[]>();
    const nextSnapshots = new Map<string | Message, RetrievalSource[]>();
    const evidence = new Map<string, RetrievalSource>();
    for (const message of messages) {
      for (const source of readMessageKnowledgeSources(message))
        evidence.set(source.id, source);
      if (message.type === "ai") {
        const key = message.id ?? message;
        const next = [...evidence.values()];
        const previous = previousKnowledgeSnapshotsRef.current.get(key);
        const snapshot =
          previous?.length === next.length &&
          previous.every((source, index) => source.id === next[index]?.id)
            ? previous
            : next;
        byMessage.set(message, snapshot);
        nextSnapshots.set(key, snapshot);
      }
    }
    previousKnowledgeSnapshotsRef.current = nextSnapshots;
    return byMessage;
  }, [messages, readMessageKnowledgeSources]);
  const groupedMessages = useStableMessageGroups(messages, thread.isLoading);
  const isSteeredRun = useCallback(
    (message: Message) => {
      const runId =
        getMessageRunId(message) ?? message.additional_kwargs?.run_id;
      const progress = thread.values.applied_run_inputs;
      return !!progress?.ids.length && runId === progress.run_id;
    },
    [thread.values.applied_run_inputs],
  );
  // Schedule event lines sit at the end of the turn they followed.
  const placedTaskEvents = useMemo(
    () =>
      scheduledTaskEvents && scheduledTaskEvents.length > 0
        ? placeTaskEvents(groupedMessages, scheduledTaskEvents, {
            hasMoreHistory: Boolean(hasMoreHistory),
          })
        : null,
    [groupedMessages, scheduledTaskEvents, hasMoreHistory],
  );
  // Stable historical groups survive streaming updates. Weak keys also release
  // cached targets when pagination or a thread change removes those groups.
  const reasoningTargetsCache = useRef(
    new WeakMap<ThreadMessageGroup, Message[]>(),
  );
  const chapters = useMemo(
    () =>
      buildConversationChapters(
        groupedMessages,
        t.conversation.outlineAttachmentFallback,
      ),
    [groupedMessages, t.conversation.outlineAttachmentFallback],
  );
  const conversationOutlineEnabled =
    enableConversationOutline &&
    chapters.length >= CONVERSATION_OUTLINE_MIN_TURNS;
  const virtualMessageListRef = useRef<VirtualMessageListHandle | null>(null);
  const [activeChapter, setActiveChapter] = useState<{
    threadId: string;
    chapterId: string;
  } | null>(null);
  const activeChapterId =
    activeChapter?.threadId === threadId &&
    chapters.some((chapter) => chapter.id === activeChapter.chapterId)
      ? activeChapter.chapterId
      : (chapters.at(-1)?.id ?? null);
  const handleActiveGroupChange = useCallback(
    (groupIndex: number) => {
      let chapterId: string | undefined;
      for (const chapter of chapters) {
        if (chapter.groupIndex > groupIndex) {
          break;
        }
        chapterId = chapter.id;
      }
      if (chapterId) {
        setActiveChapter((current) =>
          current?.threadId === threadId && current.chapterId === chapterId
            ? current
            : { threadId, chapterId },
        );
      }
    },
    [chapters, threadId],
  );
  const handleChapterSelect = useCallback(
    (chapterId: string) => {
      const chapter = chapters.find((candidate) => candidate.id === chapterId);
      if (!chapter) {
        return;
      }
      setActiveChapter({ threadId, chapterId });
      virtualMessageListRef.current?.scrollToGroup(chapter.groupIndex, {
        align: "start",
        behavior: "auto",
      });
    },
    [chapters, threadId],
  );
  const browserView = useMaybeBrowserView();
  const pushBrowserFrame = browserView?.pushFrame;
  const messageCount = messages.length;
  // Start from mount or the loading edge, then move back to the active run's
  // server start once known: a run observed mid-flight began before this view.
  const [turnStartTime, setTurnStartTime] = useState<number | null>(() =>
    thread.isLoading ? Date.now() : null,
  );
  const turnStartTimeRef = useRef(turnStartTime);
  const [clientDurationsByGroupId, setClientDurationsByGroupId] = useState<
    ReadonlyMap<string, number>
  >(() => new Map());
  const prevIsLoading = useRef(thread.isLoading);

  useEffect(() => {
    if (thread.isLoading && !prevIsLoading.current) {
      const now = Date.now();
      turnStartTimeRef.current = now;
      setTurnStartTime(now);
    } else if (!thread.isLoading && prevIsLoading.current) {
      const startTime = turnStartTimeRef.current;
      const lastAssistantGroup = [...groupedMessages]
        .reverse()
        .find((group) => group.type !== "human" && group.id);
      if (startTime !== null && lastAssistantGroup?.id && !thread.error) {
        const duration = Math.max(
          0,
          Math.floor((Date.now() - startTime) / 1000),
        );
        const key = `${threadId}:${lastAssistantGroup.id}`;
        setClientDurationsByGroupId((current) => {
          const next = new Map(current);
          next.set(key, duration);
          return next;
        });
      }
      turnStartTimeRef.current = null;
      setTurnStartTime(null);
    }
    prevIsLoading.current = thread.isLoading;
  }, [groupedMessages, thread.error, thread.isLoading, threadId]);

  // Pin a freshly sent user turn to the top of the viewport, ChatGPT-style:
  // the reply then grows downward below the reading position instead of the
  // viewport chasing the bottom. The list escapes the stick lock and grows a
  // flexible end spacer so the last row can actually reach the top (see
  // `pinGroupKey` in VirtualMessageList); scrolling down or the
  // scroll-to-bottom button re-locks the follow.
  //
  // "Freshly sent" is identified by the optimistic message identity
  // (LOCAL_HUMAN_MESSAGE_ID_PREFIX, minted once per turn in the thread hooks
  // and shared with the server echo), not by comparing group tails: the
  // optimistic append can render before `isLoading` flips, and a regenerate
  // masks the superseded assistant messages first, which exposes an existing
  // human turn as the last group mid-run. Identity also excludes history
  // loads (prepend), thread switches and restoring a mid-run thread.
  const [pinGroupKey, setPinGroupKey] = useState<string | null>(null);
  const [pinSpacerHeight, setPinSpacerHeight] = useState(0);
  const lastSeenThreadIdRef = useRef(threadId);
  const pinnedKeysRef = useRef<Set<string>>(new Set());
  // Captured during the first render, not inside the effect: React StrictMode
  // (the dev default) runs effects mount → cleanup → mount with refs
  // preserved, so a run-once flag mutated in the effect would let the second
  // pass fall through and pin a restored mid-run thread. The mount-time tail
  // absorbs idempotently on every pass.
  const mountTailKeyRef = useRef<string | null | undefined>(undefined);
  if (mountTailKeyRef.current === undefined) {
    const firstGroup = groupedMessages.at(-1);
    mountTailKeyRef.current =
      firstGroup?.id ?? firstGroup?.messages[0]?.id ?? null;
  }
  useEffect(() => {
    const lastGroup = groupedMessages.at(-1);
    const lastGroupKey = lastGroup?.id ?? lastGroup?.messages[0]?.id;
    if (lastGroupKey != null && lastGroupKey === mountTailKeyRef.current) {
      // The tail that already existed at mount (restoring a mid-run thread)
      // is never a fresh send.
      pinnedKeysRef.current.add(lastGroupKey);
    }
    if (lastSeenThreadIdRef.current !== threadId) {
      lastSeenThreadIdRef.current = threadId;
      setPinGroupKey(null);
      if (lastGroupKey) pinnedKeysRef.current.add(lastGroupKey);
      return;
    }
    if (!thread.isLoading) {
      // The run finished (or never started): drop the pin so the end spacer
      // collapses with it.
      setPinGroupKey(null);
      return;
    }
    if (
      lastGroup?.type === "human" &&
      lastGroupKey?.startsWith(LOCAL_HUMAN_MESSAGE_ID_PREFIX) &&
      !pinnedKeysRef.current.has(lastGroupKey)
    ) {
      pinnedKeysRef.current.add(lastGroupKey);
      setPinGroupKey(lastGroupKey);
    }
  }, [groupedMessages, thread.isLoading, threadId]);

  useEffect(() => {
    const startTime = turnStartTimeRef.current;
    if (
      !thread.isLoading ||
      startTime === null ||
      activeRunStartedAt === null ||
      activeRunStartedAt >= startTime
    ) {
      return;
    }
    turnStartTimeRef.current = activeRunStartedAt;
    setTurnStartTime(activeRunStartedAt);
  }, [activeRunStartedAt, thread.isLoading]);

  useEffect(() => {
    // Only the primary chat surface drives the shared browser panel. The
    // sidecar renders a different thread's messages against the same
    // BrowserViewProvider; pushing its frames would make the panel resolve
    // another thread's screenshot with the primary threadId (404 / wrong page).
    if (sidecarSurface || !pushBrowserFrame) {
      return;
    }
    for (let i = messages.length - 1; i >= 0; i--) {
      const message = messages[i];
      if (message?.type !== "tool") {
        continue;
      }
      const meta = (
        message.additional_kwargs as
          | {
              browser_view?: {
                screenshot?: string;
                url?: string;
                title?: string;
              };
            }
          | undefined
      )?.browser_view;
      if (meta && typeof meta.screenshot === "string") {
        pushBrowserFrame({
          screenshot: meta.screenshot,
          url: meta.url,
          title: meta.title,
        });
        return;
      }
    }
    // messages is intentionally read (not a dep) so token updates do not
    // repeatedly scan long history looking for the last browser frame.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [messageCount, pushBrowserFrame, sidecarSurface]);
  const [regeneratingMessageId, setRegeneratingMessageId] = useState<
    string | null
  >(null);
  const [pendingHumanInputRequestIds, setPendingHumanInputRequestIds] =
    useState<Set<string>>(() => new Set());
  const previousHumanInputThreadError = useRef<unknown>(thread.error);
  const [branchingMessageId, setBranchingMessageId] = useState<string | null>(
    null,
  );
  const [editingMessageId, setEditingMessageId] = useState<string | null>(null);
  const hasActiveAssistantText = useMemo(() => {
    let lastHumanIndex = -1;
    for (let i = groupedMessages.length - 1; i >= 0; i--) {
      if (groupedMessages[i]?.type === "human") {
        lastHumanIndex = i;
        break;
      }
    }
    if (lastHumanIndex === -1) return false;
    return groupedMessages
      .slice(lastHumanIndex)
      .some((g) => g.type === "assistant");
  }, [groupedMessages]);
  const updateSubtask = useUpdateSubtask();
  const lastGroupIndex = groupedMessages.length - 1;
  const renderedSubtasks = useMemo(
    () =>
      collectRenderedSubtasks(
        groupedMessages,
        { isLoading: thread.isLoading, activeRunId, hasMoreHistory },
        t.subtasks.failed,
        t.subtasks.subtask,
      ),
    [
      groupedMessages,
      activeRunId,
      hasMoreHistory,
      t.subtasks.failed,
      t.subtasks.subtask,
      thread.isLoading,
    ],
  );

  useEffect(() => {
    // Synchronize message-derived snapshots after render. The task context
    // ignores identical updates, so streamed re-renders remain idempotent.
    for (const task of renderedSubtasks.updates) {
      updateSubtask(task);
    }
  }, [renderedSubtasks, updateSubtask]);
  const previousTurnUsageStateRef = useRef<AssistantTurnUsageState | undefined>(
    undefined,
  );
  const turnUsageMessagesByGroupIndex = useMemo(() => {
    const state = deriveAssistantTurnUsageState(
      groupedMessages,
      previousTurnUsageStateRef.current,
    );
    previousTurnUsageStateRef.current = state;
    return state.byGroupIndex;
  }, [groupedMessages]);
  const runDurationDisplaysByGroupIndex = useMemo(
    () => getRunDurationDisplaysByGroupIndex(groupedMessages),
    [groupedMessages],
  );
  const artifactArchiveCandidatesByGroupIndex = useMemo(
    () => getArtifactArchiveCandidatesByGroupIndex(groupedMessages),
    [groupedMessages],
  );
  const intermediateOutputVersionsByRun = useMemo(
    () => getIntermediateOutputVersionsByRun(messages),
    [messages],
  );
  const workspaceChangeAnchorGroupIndices = useMemo(
    () => getWorkspaceChangeAnchorGroupIndices(groupedMessages),
    [groupedMessages],
  );
  const skillUsageByGroupIndex = useMemo(
    () => getSkillUsageByGroupIndex(groupedMessages),
    [groupedMessages],
  );
  useEffect(() => {
    setClientDurationsByGroupId((current) => {
      let next: Map<string, number> | undefined;
      runDurationDisplaysByGroupIndex.forEach((displays, groupIndex) => {
        const groupId = groupedMessages[groupIndex]?.id;
        if (displays.length === 0 || !groupId) {
          return;
        }
        const key = `${threadId}:${groupId}`;
        if (!current.has(key)) {
          return;
        }
        next ??= new Map(current);
        next.delete(key);
      });
      return next ?? current;
    });
  }, [groupedMessages, runDurationDisplaysByGroupIndex, threadId]);
  const tokenDebugSteps = useMemo(
    () =>
      tokenUsageInlineMode === "step_debug"
        ? buildTokenDebugSteps(messages, t)
        : EMPTY_TOKEN_DEBUG_STEPS,
    [messages, t, tokenUsageInlineMode],
  );
  const showTokenDebugSummaries = tokenUsageInlineMode === "step_debug";
  const tokenDebugStepsByMessageId = useMemo(() => {
    const stepsByMessageId = new Map<string, TokenDebugStep[]>();
    for (const step of tokenDebugSteps) {
      const messageId = step.messageId;
      if (!messageId) {
        continue;
      }
      const steps = stepsByMessageId.get(messageId);
      if (steps) {
        steps.push(step);
      } else {
        stepsByMessageId.set(messageId, [step]);
      }
    }
    return stepsByMessageId;
  }, [tokenDebugSteps]);
  const getTokenDebugStepsForMessages = useCallback(
    (groupMessages: Message[]) => {
      if (!showTokenDebugSummaries) {
        return EMPTY_TOKEN_DEBUG_STEPS;
      }
      const steps: TokenDebugStep[] = [];
      for (const message of groupMessages) {
        if (!message.id) {
          continue;
        }
        const matched = tokenDebugStepsByMessageId.get(message.id);
        if (matched) {
          steps.push(...matched);
        }
      }
      return steps;
    },
    [showTokenDebugSummaries, tokenDebugStepsByMessageId],
  );
  const [settledStreamMetadataState, setSettledStreamMetadataState] =
    useState<SettledStreamMetadataState>();
  useEffect(() => {
    if (thread.isLoading) {
      return;
    }
    const snapshot = getStreamMetadataSnapshot(
      messages,
      thread.getMessagesMetadata,
    );
    setSettledStreamMetadataState((previous) => {
      if (
        previous?.threadId === threadId &&
        areStreamMetadataSnapshotsEqual(previous.snapshot, snapshot)
      ) {
        return previous;
      }
      return { threadId, snapshot };
    });
  }, [messages, thread.getMessagesMetadata, thread.isLoading, threadId]);
  const settledStreamMetadata =
    settledStreamMetadataState?.threadId === threadId
      ? settledStreamMetadataState.snapshot
      : undefined;
  const streamingMessages = useMemo(
    () =>
      getStreamingMessageLookup(
        messages,
        thread.isLoading,
        thread.getMessagesMetadata,
        settledStreamMetadata,
      ),
    [
      messages,
      settledStreamMetadata,
      thread.getMessagesMetadata,
      thread.isLoading,
    ],
  );

  const humanInputState = useMemo(
    () =>
      deriveHumanInputThreadState(
        messages,
        (message) => !isHiddenFromUIMessage(message),
        activeHumanInputRequestId,
      ),
    [activeHumanInputRequestId, messages],
  );

  useEffect(() => {
    if (pendingHumanInputRequestIds.size === 0) {
      return;
    }
    setPendingHumanInputRequestIds((previous) => {
      const next = new Set(previous);
      for (const requestId of previous) {
        if (humanInputState.answeredResponses.has(requestId)) {
          next.delete(requestId);
        }
      }
      return next.size === previous.size ? previous : next;
    });
  }, [humanInputState.answeredResponses, pendingHumanInputRequestIds.size]);

  useEffect(() => {
    const previousError = previousHumanInputThreadError.current;
    previousHumanInputThreadError.current = thread.error;

    if (
      !shouldClearPendingHumanInputOnThreadError({
        currentError: thread.error,
        pendingRequestCount: pendingHumanInputRequestIds.size,
        previousError,
      })
    ) {
      return;
    }

    // `sendMessage` can return after dispatching while the SDK stream later
    // reports an async error through `thread.error`. In that case the hidden
    // human reply never reaches history, so unlock the card for retry.
    setPendingHumanInputRequestIds(new Set());
  }, [pendingHumanInputRequestIds.size, thread.error]);

  const clearPendingHumanInput = useCallback((requestId: string) => {
    setPendingHumanInputRequestIds((previous) => {
      if (!previous.has(requestId)) {
        return previous;
      }
      const next = new Set(previous);
      next.delete(requestId);
      return next;
    });
  }, []);

  const handleSubmitHumanInput = useCallback(
    async (request: HumanInputRequest, response: HumanInputResponse) => {
      setPendingHumanInputRequestIds((previous) => {
        const next = new Set(previous);
        next.add(request.request_id);
        return next;
      });

      try {
        const result = await onSubmitHumanInput?.(request, response);
        if (result === false) {
          clearPendingHumanInput(request.request_id);
        }
        return result;
      } catch (error) {
        clearPendingHumanInput(request.request_id);
        toast.error(error instanceof Error ? error.message : String(error));
        return false;
      }
    },
    [clearPendingHumanInput, onSubmitHumanInput],
  );

  const latestAssistantGroupId = useMemo(() => {
    if (thread.isLoading) {
      return null;
    }
    for (let i = groupedMessages.length - 1; i >= 0; i -= 1) {
      const group = groupedMessages[i];
      if (group?.type === "assistant") {
        return group.id;
      }
    }
    return null;
  }, [groupedMessages, thread.isLoading]);
  const branchableAssistantGroupIds = useMemo(
    () => getBranchableAssistantGroupIds(groupedMessages, thread.isLoading),
    [groupedMessages, thread.isLoading],
  );
  const latestEditableTurn = useMemo(
    () => getLatestEditableTurn(groupedMessages, thread.isLoading),
    [groupedMessages, thread.isLoading],
  );
  const latestEditableHumanMessageId = latestEditableTurn?.humanMessage.id;
  const replayActionBusy =
    regeneratingMessageId != null ||
    branchingMessageId != null ||
    editingMessageId != null;

  const clearSelectionToolbar = useCallback(() => {
    setSelectionToolbar(null);
  }, []);

  useEffect(() => {
    if (!selectionToolbar) {
      return;
    }

    const hideOnScroll = () => {
      setSelectionToolbar(null);
    };
    const hideOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setSelectionToolbar(null);
      }
    };

    window.addEventListener("scroll", hideOnScroll, true);
    document.addEventListener("keydown", hideOnEscape);
    return () => {
      window.removeEventListener("scroll", hideOnScroll, true);
      document.removeEventListener("keydown", hideOnEscape);
    };
  }, [selectionToolbar]);

  const handleAssistantTextSelection = useCallback(
    (
      event: MouseEvent<HTMLDivElement>,
      message: Message,
      displayIndex: number,
    ) => {
      if (
        !enableSidecarActions ||
        thread.isLoading ||
        !sidecar ||
        message.type !== "ai"
      ) {
        return;
      }

      const selection = window.getSelection();
      const selectedText = selection?.toString().trim();
      if (
        !selection ||
        selection.isCollapsed ||
        !selectedText ||
        selection.rangeCount === 0
      ) {
        setSelectionToolbar(null);
        return;
      }

      if (!selection.anchorNode || !selection.focusNode) {
        return;
      }

      // Widen containment to the shared assistant-turn container so a selection
      // that spans multiple AI messages within the same turn still yields a
      // toolbar (#3553). Fall back to the per-message wrapper if the turn
      // container can't be found.
      const turnContainer =
        event.currentTarget.closest<HTMLElement>("[data-assistant-turn]") ??
        event.currentTarget;
      if (!turnContainer.contains(selection.anchorNode)) {
        return;
      }
      if (!turnContainer.contains(selection.focusNode)) {
        // The selection leaked into another turn/message; the quote would be
        // ambiguous, so surface a hint instead of failing silently.
        toast.info(t.sidecar.selectionCrossesMessages);
        setSelectionToolbar(null);
        return;
      }

      const nextContext = buildMessageSidecarContext(message, displayIndex, {
        selectedText,
      });
      if (!nextContext) {
        return;
      }

      // The pill is rendered with `-translate-y-full`, so anchoring it at
      // `rect.top` moves it up by its own height. When the selection sits near
      // the viewport top there isn't room above, so flip it below the selection
      // to keep both actions reachable (#3551).
      const rect = selection.getRangeAt(0).getBoundingClientRect();
      const fitsAbove =
        rect.top -
          SELECTION_TOOLBAR_MARGIN -
          SELECTION_TOOLBAR_ESTIMATED_HEIGHT >=
        0;
      setSelectionToolbar({
        context: nextContext,
        x: rect.left + rect.width / 2,
        y: fitsAbove
          ? rect.top - SELECTION_TOOLBAR_MARGIN
          : rect.bottom + SELECTION_TOOLBAR_MARGIN,
        placement: fitsAbove ? "top" : "bottom",
      });
    },
    [
      enableSidecarActions,
      sidecar,
      t.sidecar.selectionCrossesMessages,
      thread.isLoading,
    ],
  );

  const handleAddSelectionToConversation = useCallback(() => {
    if (!selectionToolbar) {
      return;
    }
    // On the sidecar surface, "add to conversation" targets the side chat's
    // own composer (activeReferences) rather than the main composer's quotes,
    // so the selected snippet is attached to the conversation the user is
    // actually reading.
    if (sidecarSurface) {
      sidecar?.openContext(selectionToolbar.context);
    } else {
      sidecar?.addContextToConversation(selectionToolbar.context);
    }
    window.getSelection()?.removeAllRanges();
    setSelectionToolbar(null);
  }, [selectionToolbar, sidecar, sidecarSurface]);

  const handleAskSelectionInSidecar = useCallback(() => {
    if (!selectionToolbar) {
      return;
    }
    sidecar?.openContext(selectionToolbar.context);
    window.getSelection()?.removeAllRanges();
    setSelectionToolbar(null);
  }, [selectionToolbar, sidecar]);

  const renderAssistantActions = useCallback(
    (
      messages: Message[],
      isStreaming: boolean,
      enableBranchForTurn: boolean,
      enableRegenerateForTurn: boolean,
      skills?: SkillUsage[],
    ) => {
      const clipboardData = getAssistantTurnCopyData(messages, { isStreaming });
      const actionTarget = [...messages]
        .reverse()
        .find((message) => message.type === "ai" && message.id);
      const assistantMessageIds = messages
        .filter((message) => message.type === "ai" && message.id)
        .map((message) => message.id)
        .filter((id): id is string => typeof id === "string");
      if (!clipboardData && !actionTarget) {
        return null;
      }

      return (
        <div className="mt-2 flex justify-start gap-1 opacity-100 transition-opacity delay-200 duration-300 focus-within:opacity-100 has-[[data-state=open]]:opacity-100 sm:opacity-0 sm:group-hover/assistant-turn:opacity-100">
          {clipboardData && <CopyButton clipboardData={clipboardData} />}
          {!isStreaming && skills && <SkillUsageMenu skills={skills} />}
          {enableBranchForTurn &&
            !isStreaming &&
            actionTarget?.id &&
            onBranchTurn && (
              <Tooltip content={t.common.branch}>
                <Button
                  aria-label={t.common.branch}
                  size="icon-sm"
                  type="button"
                  variant="ghost"
                  disabled={
                    !canBranch ||
                    replayActionBusy ||
                    branchingMessageId === actionTarget.id
                  }
                  onClick={() => {
                    const targetId = actionTarget.id;
                    if (!targetId) {
                      return;
                    }
                    setBranchingMessageId(targetId);
                    void Promise.resolve(
                      onBranchTurn(targetId, assistantMessageIds),
                    ).finally(() => {
                      setBranchingMessageId(null);
                    });
                  }}
                >
                  <GitBranchPlusIcon
                    className={cn(
                      "size-4",
                      branchingMessageId === actionTarget.id && "animate-pulse",
                    )}
                  />
                </Button>
              </Tooltip>
            )}
          {enableRegenerateForTurn &&
            actionTarget?.id &&
            onRegenerateMessage && (
              <Tooltip
                content={
                  isSteeredRun(actionTarget)
                    ? t.inputBox.runInputReplayUnavailable
                    : t.common.regenerate
                }
              >
                <Button
                  aria-label={t.common.regenerate}
                  size="icon-sm"
                  type="button"
                  variant="ghost"
                  disabled={
                    !canRegenerate ||
                    isSteeredRun(actionTarget) ||
                    replayActionBusy ||
                    regeneratingMessageId === actionTarget.id
                  }
                  onClick={() => {
                    const targetId = actionTarget.id;
                    if (!targetId) {
                      return;
                    }
                    setRegeneratingMessageId(targetId);
                    void Promise.resolve(
                      onRegenerateMessage?.(targetId, assistantMessageIds),
                    ).finally(() => {
                      setRegeneratingMessageId(null);
                    });
                  }}
                >
                  <RefreshCcwIcon
                    className={cn(
                      "size-4",
                      regeneratingMessageId === actionTarget.id &&
                        "animate-spin",
                    )}
                  />
                </Button>
              </Tooltip>
            )}
        </div>
      );
    },
    [
      branchingMessageId,
      canBranch,
      canRegenerate,
      isSteeredRun,
      onBranchTurn,
      onRegenerateMessage,
      regeneratingMessageId,
      replayActionBusy,
      t.common.branch,
      t.common.regenerate,
      t.inputBox.runInputReplayUnavailable,
    ],
  );

  const renderTokenUsage = useCallback(
    ({
      messages,
      turnUsageMessages,
      inlineDebug = true,
      debugMessageIds,
    }: {
      messages: Message[];
      turnUsageMessages?: Message[] | null;
      inlineDebug?: boolean;
      debugMessageIds?: string[];
    }) => {
      if (tokenUsageInlineMode === "per_turn") {
        return (
          <MessageTokenUsageList
            enabled={true}
            isLoading={thread.isLoading}
            messages={turnUsageMessages ?? []}
          />
        );
      }

      if (showTokenDebugSummaries && inlineDebug) {
        const messageIds = new Set(
          debugMessageIds ??
            messages
              .filter((message) => message.type === "ai")
              .map((message) => message.id)
              .filter((id): id is string => typeof id === "string"),
        );
        return (
          <MessageTokenUsageDebugList
            enabled={true}
            isLoading={thread.isLoading}
            steps={tokenDebugSteps.filter((step) =>
              messageIds.has(step.messageId),
            )}
          />
        );
      }

      return null;
    },
    [
      showTokenDebugSummaries,
      thread.isLoading,
      tokenDebugSteps,
      tokenUsageInlineMode,
    ],
  );

  const stateArtifactPaths = extractArtifactsFromThread(thread);
  const threadArtifactPaths = useMemo(
    () => collectThreadArtifactPaths(stateArtifactPaths, messages),
    [stateArtifactPaths, messages],
  );
  const artifactPaths = useStableArtifactPaths(threadArtifactPaths);
  // Message text rendered outside MessageListItem resolves artifact links too.
  const threadLinkComponents = useMemo(
    () => ({ a: createMarkdownLinkComponent(threadId) }),
    [threadId],
  );

  if (thread.isThreadLoading && messages.length === 0) {
    return <MessageListSkeleton />;
  }

  const getGroupRunDurations = (
    group: (typeof groupedMessages)[number],
    groupIndex: number,
  ): RunDurationDisplay[] => {
    const persistedDisplays = runDurationDisplaysByGroupIndex[groupIndex] ?? [];
    const clientDuration =
      !thread.error && group.id
        ? clientDurationsByGroupId.get(`${threadId}:${group.id}`)
        : undefined;
    return persistedDisplays.length > 0
      ? persistedDisplays
      : clientDuration !== undefined
        ? [
            {
              runId: `client:${group.id}`,
              durationSeconds: clientDuration,
            },
          ]
        : [];
  };

  const withRunDuration = (
    group: (typeof groupedMessages)[number],
    groupIndex: number,
    content: ReactNode,
    inlineDurationRunIds: string[] = [],
  ) => {
    const displays = getGroupRunDurations(group, groupIndex).filter(
      (display) => !inlineDurationRunIds.includes(display.runId),
    );
    if (!content && displays.length === 0) {
      return null;
    }

    return (
      <div
        key={`duration-group:${group.id ?? groupIndex}`}
        className="flex w-full flex-col gap-2"
      >
        {displays.map((display) => (
          <RunDuration
            key={display.runId}
            durationSeconds={display.durationSeconds}
          />
        ))}
        {content}
      </div>
    );
  };
  const renderComputerTakeoverCards = (groupMessages: Message[]) => {
    const requests = extractComputerTakeoverRequests(groupMessages);
    if (requests.length === 0) {
      return null;
    }
    return requests.map((request) => {
      const answeredResponse =
        humanInputState.answeredResponses.get(request.request_id) ?? null;
      const pending = pendingHumanInputRequestIds.has(request.request_id);
      return (
        <div className="mt-4" key={request.request_id}>
          <ComputerTakeoverCard
            answeredResponse={answeredResponse}
            disabled={
              thread.isLoading ||
              pending ||
              Boolean(answeredResponse) ||
              humanInputState.latestOpenRequestId !== request.request_id ||
              !onSubmitHumanInput
            }
            pending={pending}
            request={request}
            threadId={threadId}
            onSubmit={
              onSubmitHumanInput
                ? (response) => handleSubmitHumanInput(request, response)
                : undefined
            }
          />
        </div>
      );
    });
  };
  const renderTaskEventLines = (
    events: readonly ScheduledTaskEvent[] | undefined,
    className?: string,
  ) =>
    events && events.length > 0 ? (
      <div className={cn("flex w-full flex-col gap-3", className)}>
        {events.map((event) => (
          <ScheduledTaskEventLine key={event.id} event={event} />
        ))}
      </div>
    ) : null;
  return (
    <KnowledgeSourcesProvider messages={thread.messages}>
      <Conversation
        className={cn("flex size-full flex-col justify-center", className)}
        data-testid={testId}
        initial={initialScroll}
        resize={resizeScroll}
      >
        <ConversationContent className="mx-auto w-full max-w-(--container-width-md) gap-8 pt-8">
          <LoadMoreHistoryIndicator
            isLoading={isHistoryLoading}
            hasMore={hasMoreHistory}
            loadMore={loadMoreHistory}
          />
          <VirtualMessageList
            ref={virtualMessageListRef}
            groups={groupedMessages}
            isLoading={thread.isLoading}
            pinGroupKey={pinGroupKey}
            onPinSpacerHeightChange={setPinSpacerHeight}
            onActiveGroupChange={
              conversationOutlineEnabled ? handleActiveGroupChange : undefined
            }
            renderAfterGroup={
              placedTaskEvents
                ? (groupIndex) =>
                    renderTaskEventLines(
                      placedTaskEvents.afterGroup.get(groupIndex),
                      "mt-8",
                    )
                : undefined
            }
            renderGroup={(group, groupIndex) => {
              const turnUsageMessages =
                turnUsageMessagesByGroupIndex[groupIndex];
              const groupIsLoading =
                thread.isLoading && groupIndex === lastGroupIndex;

              const reasoningDurations = new Map<Message, RunDurationDisplay>();
              const displays = groupIsLoading
                ? []
                : getGroupRunDurations(group, groupIndex);
              if (displays.length > 0) {
                let reasoningTargets = reasoningTargetsCache.current.get(group);
                if (!reasoningTargets) {
                  reasoningTargets = getRenderedReasoningMessages(group);
                  reasoningTargetsCache.current.set(group, reasoningTargets);
                }
                for (const display of displays) {
                  const target = reasoningTargets.find(
                    (message) =>
                      getMessageRunId(message) === display.runId ||
                      display.runId === `client:${group.id}`,
                  );
                  if (target) reasoningDurations.set(target, display);
                }
              }
              const inlineDurationRunIds = [...reasoningDurations.values()].map(
                (display) => display.runId,
              );

              if (group.type === "human" && group.scheduledOrigin) {
                // A scheduled launch: the run block replaces the launched
                // prompt; it is the task's, so it has no edit or copy actions.
                return withRunDuration(
                  group,
                  groupIndex,
                  <ScheduledRunPrompt origin={group.scheduledOrigin} />,
                );
              }
              if (group.type === "human" || group.type === "assistant") {
                return withRunDuration(
                  group,
                  groupIndex,
                  <div
                    data-assistant-turn={
                      group.type === "assistant" ? "" : undefined
                    }
                    className={cn(
                      "w-full",
                      group.type === "assistant" && "group/assistant-turn",
                    )}
                  >
                    {group.messages.map((msg) => {
                      const isLatestEditableHumanMessage =
                        group.type === "human" &&
                        !group.scheduledOrigin &&
                        !msg.additional_kwargs?.run_input_id &&
                        !isSteeredRun(msg) &&
                        Boolean(msg.id) &&
                        msg.id === latestEditableHumanMessageId &&
                        !replayActionBusy &&
                        Boolean(onEditAndRegenerateMessage);
                      const item = (
                        <MessageListItem
                          message={msg}
                          knowledgeSources={knowledgeSourcesByMessage.get(msg)}
                          isLoading={
                            thread.isLoading &&
                            groupIndex === groupedMessages.length - 1
                          }
                          threadId={threadId}
                          artifactPaths={artifactPaths}
                          runId={
                            group.type === "assistant"
                              ? (msg as { run_id?: string }).run_id
                              : undefined
                          }
                          durationSeconds={
                            reasoningDurations.get(msg)?.durationSeconds
                          }
                          showCopyButton={group.type !== "assistant"}
                          showWorkspaceChanges={workspaceChangeAnchorGroupIndices.has(
                            groupIndex,
                          )}
                          intermediateOutputVersions={intermediateOutputVersionsByRun.get(
                            getMessageRunId(msg) ?? "",
                          )}
                          canEdit={isLatestEditableHumanMessage && canEdit}
                          editLockedByGoal={
                            isLatestEditableHumanMessage && editLockedByGoal
                          }
                          isEditPending={editingMessageId === msg.id}
                          onEditAndRegenerate={
                            group.type === "human" &&
                            !group.scheduledOrigin &&
                            msg.id &&
                            onEditAndRegenerateMessage
                              ? async (replacementText, workerReferences) => {
                                  const targetId = msg.id;
                                  if (!targetId) {
                                    return false;
                                  }
                                  setEditingMessageId(targetId);
                                  try {
                                    return await onEditAndRegenerateMessage(
                                      targetId,
                                      replacementText,
                                      workerReferences,
                                    );
                                  } finally {
                                    setEditingMessageId(null);
                                  }
                                }
                              : undefined
                          }
                        />
                      );

                      if (
                        group.type !== "assistant" ||
                        !enableSidecarActions ||
                        msg.type !== "ai"
                      ) {
                        return <div key={`${group.id}/${msg.id}`}>{item}</div>;
                      }

                      return (
                        <div
                          key={`${group.id}/${msg.id}`}
                          onMouseUp={(event) =>
                            handleAssistantTextSelection(
                              event,
                              msg,
                              groupIndex + 1,
                            )
                          }
                        >
                          {item}
                        </div>
                      );
                    })}
                    {renderTokenUsage({
                      messages: group.messages,
                      turnUsageMessages,
                    })}
                    {group.type === "assistant" &&
                      renderAssistantActions(
                        group.messages,
                        isAssistantMessageGroupStreaming(
                          group.messages,
                          streamingMessages,
                        ),
                        group.id !== undefined &&
                          branchableAssistantGroupIds.has(group.id),
                        !group.messages.some(
                          (message) =>
                            message.type === "ai" &&
                            "run_id" in message &&
                            typeof message.run_id === "string" &&
                            waitingForInputRunIds.has(message.run_id),
                        ) && group.id === latestAssistantGroupId,
                        sidecarSurface
                          ? undefined
                          : skillUsageByGroupIndex.get(groupIndex),
                      )}
                    {group.type === "assistant" &&
                    approvalRequests.length > 0 &&
                    groupIndex === lastGroupIndex ? (
                      <p
                        className="text-muted-foreground flex items-center gap-1.5 text-sm"
                        data-testid="awaiting-approval"
                        role="status"
                      >
                        <ShieldCheckIcon className="size-4" />
                        {t.humanInput.approval.waiting}
                      </p>
                    ) : null}
                  </div>,
                  inlineDurationRunIds,
                );
              } else if (group.type === "assistant:clarification") {
                const message = group.messages[0];
                if (!message) {
                  return null;
                }

                const humanInputRequest = extractHumanInputRequest(message);
                if (humanInputRequest) {
                  const answeredResponse =
                    humanInputState.answeredResponses.get(
                      humanInputRequest.request_id,
                    ) ?? null;
                  const pending = pendingHumanInputRequestIds.has(
                    humanInputRequest.request_id,
                  );
                  const canSubmit =
                    onSubmitHumanInput &&
                    humanInputState.latestOpenRequestId ===
                      humanInputRequest.request_id;
                  return withRunDuration(
                    group,
                    groupIndex,
                    <div className="w-full">
                      <MessageArtifactPathsContext.Provider
                        value={artifactPaths}
                      >
                        <HumanInputCard
                          key={JSON.stringify([
                            threadId,
                            humanInputRequest.request_id,
                          ])}
                          allowFileUploads={allowFileUploads}
                          answeredResponse={answeredResponse}
                          disabled={
                            thread.isLoading ||
                            pending ||
                            Boolean(answeredResponse) ||
                            !canSubmit
                          }
                          pending={pending}
                          request={humanInputRequest}
                          threadId={threadId}
                          onSubmit={
                            canSubmit
                              ? (response) =>
                                  handleSubmitHumanInput(
                                    humanInputRequest,
                                    response,
                                  )
                              : undefined
                          }
                        />
                      </MessageArtifactPathsContext.Provider>
                      {renderTokenUsage({
                        messages: group.messages,
                        turnUsageMessages,
                      })}
                    </div>,
                  );
                }

                if (hasContent(message)) {
                  return withRunDuration(
                    group,
                    groupIndex,
                    <div className="w-full">
                      <MessageArtifactPathsContext.Provider
                        value={artifactPaths}
                      >
                        <MarkdownContent
                          content={extractContentFromMessage(message)}
                          isLoading={thread.isLoading}
                          components={threadLinkComponents}
                        />
                      </MessageArtifactPathsContext.Provider>
                      {renderTokenUsage({
                        messages: group.messages,
                        turnUsageMessages,
                      })}
                    </div>,
                  );
                }
                return withRunDuration(group, groupIndex, null);
              } else if (group.type === "assistant:background-task") {
                return withRunDuration(
                  group,
                  groupIndex,
                  <div className="flex w-full flex-col gap-2">
                    {group.receipts.map((receipt, index) => (
                      <BackgroundTaskReceiptCard
                        key={`${receipt.taskId}:${group.messages[index]?.id ?? index}`}
                        receipt={receipt}
                      />
                    ))}
                    {renderTokenUsage({
                      messages: group.messages,
                      turnUsageMessages,
                    })}
                  </div>,
                );
              } else if (group.type === "assistant:scheduled-task") {
                return withRunDuration(
                  group,
                  groupIndex,
                  <div className="w-full">
                    <ScheduledTaskCard result={group.scheduleResult} />
                    {renderTokenUsage({
                      messages: group.messages,
                      turnUsageMessages,
                    })}
                  </div>,
                );
              } else if (group.type === "assistant:present-files") {
                const files = new Set<string>();
                for (const message of group.messages) {
                  if (hasPresentFiles(message)) {
                    const presentFiles = extractPresentFilesFromMessage(
                      message,
                      group.messages,
                    );
                    for (const file of presentFiles) files.add(file);
                  }
                }
                const presentedFiles = [...files];
                const archiveCandidate =
                  artifactArchiveCandidatesByGroupIndex[groupIndex];
                return withRunDuration(
                  group,
                  groupIndex,
                  <div className="w-full">
                    {group.messages[0] && hasContent(group.messages[0]) && (
                      <MessageArtifactPathsContext.Provider
                        value={artifactPaths}
                      >
                        <MarkdownContent
                          content={extractContentFromMessage(group.messages[0])}
                          isLoading={thread.isLoading}
                          className="mb-4"
                          components={threadLinkComponents}
                        />
                      </MessageArtifactPathsContext.Provider>
                    )}
                    <ArtifactFileList
                      archiveDownloadsEnabled={
                        archiveDownloadsEnabled && !thread.isLoading
                      }
                      files={presentedFiles}
                      runId={archiveCandidate?.runId}
                      threadId={threadId}
                    />
                    {renderTokenUsage({
                      messages: group.messages,
                      turnUsageMessages,
                    })}
                  </div>,
                );
              } else if (group.type === "assistant:subagent") {
                const tasks = renderedSubtasks.byGroup.get(groupIndex);
                const results: React.ReactNode[] = [];
                const subagentDebugMessageIds: string[] = [];
                if (tasks?.size) {
                  results.push(
                    <div
                      key="subtask-count"
                      className="text-muted-foreground pt-2 text-sm font-normal"
                    >
                      {t.subtasks.executing(tasks.size)}
                    </div>,
                  );
                }
                const message = group.messages[0];
                if (message?.type === "ai") {
                  if (hasReasoning(message)) {
                    results.push(
                      <MessageArtifactPathsContext.Provider
                        key={"thinking-group-" + message.id}
                        value={artifactPaths}
                      >
                        <MessageGroup
                          sidecarSurface={sidecarSurface}
                          messages={[message]}
                          durationSeconds={
                            reasoningDurations.get(message)?.durationSeconds
                          }
                          isLoading={groupIsLoading}
                          deferBrowserPreviews={thread.isLoading}
                          tokenDebugSteps={getTokenDebugStepsForMessages([
                            message,
                          ])}
                          showTokenDebugSummaries={showTokenDebugSummaries}
                          threadId={threadId}
                          toolArtifacts={thread.values?.tool_artifacts}
                        />
                      </MessageArtifactPathsContext.Provider>,
                    );
                  } else if (message.id) {
                    subagentDebugMessageIds.push(message.id);
                  }
                  for (const [
                    taskId,
                    {
                      task: fallbackTask,
                      resultMessage,
                      awaitingHistory,
                      dispatchMessageId,
                      executionRunId,
                    },
                  ] of tasks ?? []) {
                    if (awaitingHistory) {
                      results.push(
                        <div
                          key={fallbackTask.id}
                          className="flex h-9 items-center justify-between gap-2 px-4 text-sm"
                        >
                          <span className="truncate">
                            {fallbackTask.description}
                          </span>
                          {isHistoryLoading && (
                            <span className="text-muted-foreground shrink-0">
                              {t.common.loading}
                            </span>
                          )}
                        </div>,
                      );
                      continue;
                    }
                    results.push(
                      <MessageArtifactPathsContext.Provider
                        key={"task-group-" + fallbackTask.id}
                        value={artifactPaths}
                      >
                        <SubtaskCard
                          taskId={taskId}
                          threadId={threadId}
                          runId={executionRunId}
                          dispatchMessageId={dispatchMessageId}
                          allowLegacyLive={
                            !isHistoryLoading &&
                            renderedSubtasks.canUseLegacyLive(taskId)
                          }
                          allowLegacySteps={
                            !isHistoryLoading &&
                            renderedSubtasks.canUseLegacyHistory(
                              executionRunId,
                              taskId,
                            )
                          }
                          isLoading={groupIsLoading}
                          fallbackTask={fallbackTask}
                          resultMessage={resultMessage}
                        />
                      </MessageArtifactPathsContext.Provider>,
                    );
                  }
                }
                return withRunDuration(
                  group,
                  groupIndex,
                  <div className="relative z-1 flex flex-col gap-2">
                    {results}
                    {renderTokenUsage({
                      messages: group.messages,
                      turnUsageMessages,
                      debugMessageIds: subagentDebugMessageIds,
                    })}
                  </div>,
                  inlineDurationRunIds,
                );
              }
              const awaitingApprovalForGroup =
                approvalRequests.length > 0 && groupIndex === lastGroupIndex;
              const hasTurnUsage =
                tokenUsageInlineMode === "per_turn" &&
                Boolean(turnUsageMessages?.length);
              if (
                !hasVisibleProcessingSteps(group.messages) &&
                !awaitingApprovalForGroup &&
                !hasTurnUsage
              ) {
                return withRunDuration(group, groupIndex, null);
              }
              return withRunDuration(
                group,
                groupIndex,
                <div className="w-full">
                  <MessageArtifactPathsContext.Provider value={artifactPaths}>
                    <MessageGroup
                      sidecarSurface={sidecarSurface}
                      messages={group.messages}
                      durationSeconds={
                        reasoningDurations.values().next().value
                          ?.durationSeconds
                      }
                      isLoading={groupIsLoading}
                      deferBrowserPreviews={thread.isLoading}
                      threadId={threadId}
                      tokenDebugSteps={getTokenDebugStepsForMessages(
                        group.messages,
                      )}
                      showTokenDebugSummaries={showTokenDebugSummaries}
                      toolArtifacts={thread.values?.tool_artifacts}
                      awaitingApproval={awaitingApprovalForGroup}
                    />
                    {/* The takeover result stays in its processing group, so
                        its card renders after the group's steps. */}
                    {renderComputerTakeoverCards(group.messages)}
                  </MessageArtifactPathsContext.Provider>
                  {renderTokenUsage({
                    messages: group.messages,
                    turnUsageMessages,
                    inlineDebug: false,
                  })}
                </div>,
                inlineDurationRunIds,
              );
            }}
          />
          {approvalRequests.map((request) => (
            <ToolApprovalCard
              disabled={thread.isLoading && request.transport !== "live"}
              key={
                approvalExecutionId && request.transport !== "live"
                  ? JSON.stringify([approvalExecutionId, request.request_id])
                  : request.request_id
              }
              request={request}
              onSubmit={onSubmitApproval}
            />
          ))}
          {approvalMetadataError && approvalRequests.length === 0 ? (
            <div
              className="border-destructive/30 bg-destructive/5 space-y-3 rounded-lg border p-4"
              data-testid="approval-metadata-error"
            >
              <p className="text-destructive text-sm" role="alert">
                {t.humanInput.approval.loadFailed}
              </p>
              {onReloadApprovalMetadata ? (
                <Button
                  size="sm"
                  type="button"
                  variant="outline"
                  onClick={() => void onReloadApprovalMetadata()}
                >
                  <RefreshCcwIcon className="size-4" />
                  {t.humanInput.approval.reload}
                </Button>
              ) : null}
            </div>
          ) : null}
          {approvalMetadataLoading &&
          !approvalMetadataError &&
          approvalRequests.length === 0 ? (
            <p
              className="text-muted-foreground flex items-center gap-1.5 text-sm"
              data-testid="approval-metadata-loading"
              role="status"
            >
              <ShieldCheckIcon className="size-4" />
              {t.humanInput.approval.loading}
            </p>
          ) : null}
          {renderTaskEventLines(placedTaskEvents?.tail)}
          <ComputerSessionPanel />
          {thread.isLoading && !hasActiveAssistantText && (
            <div className="w-full">
              <RunActivity startTime={turnStartTime} />
            </div>
          )}
          <div
            aria-hidden="true"
            style={{ height: `${paddingBottom + pinSpacerHeight}px` }}
          />
        </ConversationContent>
        <MessageListScrollButton
          aria-label={t.common.scrollToBottom}
          className="z-10"
          // The jump button is explicit user intent that originates outside
          // the scroll element, so its input events cannot cancel a running
          // send-pin chain; do it here.
          onPointerDown={() => virtualMessageListRef.current?.cancelPinFollow()}
        />
      </Conversation>
      {conversationOutlineEnabled && (
        <ConversationOutline
          chapters={chapters}
          activeChapterId={activeChapterId}
          onChapterSelect={handleChapterSelect}
        />
      )}
      {selectionToolbar && sidecar && (
        <div
          className={cn(
            "bg-popover text-popover-foreground border-border fixed z-50 flex -translate-x-1/2 items-center gap-1 rounded-full border p-1 shadow-lg",
            selectionToolbar.placement === "bottom"
              ? "translate-y-0"
              : "-translate-y-full",
          )}
          data-sidecar-selection-toolbar
          style={{ left: selectionToolbar.x, top: selectionToolbar.y }}
        >
          {enableConversationQuotes && (
            <Button
              className="h-8 rounded-full px-2.5 text-xs"
              size="sm"
              type="button"
              variant="ghost"
              onClick={handleAddSelectionToConversation}
              onMouseDown={(event) => event.preventDefault()}
            >
              <MessageCircleIcon className="size-3.5" />
              {t.sidecar.addToConversation}
            </Button>
          )}
          {!sidecarSurface && (
            <Button
              className="h-8 rounded-full px-2.5 text-xs"
              size="sm"
              type="button"
              variant="ghost"
              onClick={handleAskSelectionInSidecar}
              onMouseDown={(event) => event.preventDefault()}
            >
              <MessageSquarePlusIcon className="size-3.5" />
              {t.sidecar.askInSideChat}
            </Button>
          )}
          <Button
            aria-label={t.common.close}
            className="size-8 rounded-full"
            size="icon-sm"
            type="button"
            variant="ghost"
            onClick={clearSelectionToolbar}
            onMouseDown={(event) => event.preventDefault()}
          >
            <span aria-hidden="true">×</span>
          </Button>
        </div>
      )}
    </KnowledgeSourcesProvider>
  );
}
