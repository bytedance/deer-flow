"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, Expand, Folder } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import { type PromptInputMessage } from "@/components/ai-elements/prompt-input";
import { Button } from "@/components/ui/button";
import { ArtifactTrigger } from "@/components/workspace/artifacts";
import { BrowserTrigger } from "@/components/workspace/browser-view";
import { ContextUsageBadge } from "@/components/workspace/context-usage-badge";
import { ThreadWorkersTrigger } from "@/components/workspace/coordination/session-relations-card";
import { WorkerAuthorizationAlert } from "@/components/workspace/coordination/worker-authorization-alert";
import {
  useWorkerDrafts,
  WorkerComposer,
} from "@/components/workspace/coordination/worker-composer";
import { ExportTrigger } from "@/components/workspace/export-trigger";
import { GoalStatus } from "@/components/workspace/goal-status";
import {
  InputBox,
  type InputBoxSubmitOptions,
} from "@/components/workspace/input-box";
import { KnowledgeScopeSelector } from "@/components/workspace/knowledge-scope-selector";
import { MESSAGE_LIST_DEFAULT_PADDING_BOTTOM } from "@/components/workspace/messages";
import { ThreadContext } from "@/components/workspace/messages/context";
import { HumanInputCard } from "@/components/workspace/messages/human-input-card";
import { SearchableMessageList as MessageList } from "@/components/workspace/search-message-window";
import { useMarkOpenSidebarResult } from "@/components/workspace/sidebar-schedule-status";
import {
  SidecarProvider,
  SidecarTrigger,
} from "@/components/workspace/sidecar";
import { ThreadArchiveStatus } from "@/components/workspace/thread-archive-status";
import { ThreadBackgroundTasks } from "@/components/workspace/thread-background-tasks";
import { ThreadExtensionActions } from "@/components/workspace/thread-extension-actions";
import { ThreadRunInputs } from "@/components/workspace/thread-run-inputs";
import { ThreadScheduledTasksButton } from "@/components/workspace/thread-scheduled-tasks-button";
import { ThreadSubagentBatches } from "@/components/workspace/thread-subagent-batches";
import { ThreadTitle } from "@/components/workspace/thread-title";
import { TodoList } from "@/components/workspace/todo-list";
import { TokenUsageIndicator } from "@/components/workspace/token-usage-indicator";
import { useActiveGoal } from "@/components/workspace/use-active-goal";
import { Welcome } from "@/components/workspace/welcome";
import { WorkspaceSidebarTrigger } from "@/components/workspace/workspace-sidebar-trigger";
import { GatewayApiError } from "@/core/api/errors";
import { useAuth } from "@/core/auth/AuthProvider";
import { hasPermission, PERMISSIONS } from "@/core/auth/permissions";
import {
  authorizeCoordinationTask,
  cancelCoordinationTask,
  COORDINATION_TASKS_QUERY_KEY,
  getCoordinationTaskByThread,
  invalidateWorkerThreadQueries,
  resumeCoordinationTask,
  submitCoordinationInput,
  useCoordinationTaskByThread,
  useThreadCoordinationTasks,
  useWorkerTaskInputs,
  workerApprovalState,
  workerPauseKey,
  workerReplyState,
} from "@/core/coordination";
import { type WorkerReferencePayload } from "@/core/coordination/references";
import {
  useBrowserControlEnabled,
  useKnowledgeBaseEnabled,
} from "@/core/features";
import { useI18n } from "@/core/i18n/hooks";
import {
  ALL_KNOWLEDGE_SCOPE,
  buildKnowledgeScopeSnapshot,
  KNOWLEDGE_SCOPE_KEY,
  type KnowledgeScopeSelection,
} from "@/core/knowledge";
import {
  buildHumanInputResponseText,
  hasOpenHumanInputRequest,
  type HumanInputRequest,
  type HumanInputResponse,
} from "@/core/messages/human-input";
import { isHiddenFromUIMessage } from "@/core/messages/utils";
import { modelTaskInput } from "@/core/models/control";
import { useModels } from "@/core/models/hooks";
import { useModelControl } from "@/core/models/use-model-control";
import { notificationBody } from "@/core/notification/body";
import { useNotification } from "@/core/notification/hooks";
import { PROJECTS_QUERY_KEY, useProject } from "@/core/projects";
import { useThreadScheduledTaskEvents } from "@/core/scheduled-tasks/events";
import { useScheduleToolResultRefresh } from "@/core/scheduled-tasks/hooks";
import { useLocalSettings, useThreadSettings } from "@/core/settings";
import { resolveThreadContext, selectThreadModel } from "@/core/settings/store";
import type { AgentClientContext } from "@/core/threads";
import { createThread } from "@/core/threads/api";
import {
  useBranchThread,
  INFINITE_THREADS_QUERY_KEY_PREFIX,
  useThreadMetadata,
  useThreadStream,
  useThreadTokenUsage,
} from "@/core/threads/hooks";
import {
  selectContextUsage,
  selectContextUsageBreakdown,
  threadTokenUsageToTokenUsage,
} from "@/core/threads/token-usage";
import {
  pathOfThread,
  projectIdOfThread,
  textOfMessage,
} from "@/core/threads/utils";
import { uuid } from "@/core/utils/uuid";
import { env } from "@/env";
import { cn } from "@/lib/utils";

import { ChatBox } from "./chat-box";
import { useSpecificChatMode } from "./use-chat-mode";
import { useMarkOpenThreadRead } from "./use-mark-open-thread-read";
import { useThreadChat } from "./use-thread-chat";

export default function ChatPage({
  inlineProjectId,
  isVisible = true,
}: {
  inlineProjectId?: string;
  isVisible?: boolean;
}) {
  const { t, locale } = useI18n();
  const { user } = useAuth();
  const canStopStreaming = hasPermission(user, PERMISSIONS.RUNS_CANCEL);
  const router = useRouter();
  const searchParams = useSearchParams();
  const {
    threadId,
    setThreadId,
    isNewThread,
    setIsNewThread,
    resetToNewThread,
    isMock,
  } = useThreadChat(!!inlineProjectId);
  const hasWorkerThreadId = threadId.startsWith("coord-worker-");
  const workerDataEnabled =
    !isNewThread && !isMock && hasPermission(user, PERMISSIONS.RUNS_READ);
  const {
    data: workerTask,
    error: workerTaskError,
    refetch: refreshSummary,
    expectInput,
  } = useCoordinationTaskByThread(
    workerDataEnabled && hasWorkerThreadId ? threadId : undefined,
  );
  const {
    data: taskInputs,
    error: taskInputsError,
    refetch: refreshInputs,
  } = useWorkerTaskInputs(workerTask);
  const workerNotFound =
    workerTaskError instanceof GatewayApiError &&
    workerTaskError.status === 404;
  const workerLookupUnresolved =
    hasWorkerThreadId &&
    (!workerDataEnabled ||
      (!workerNotFound && (workerTask === undefined || !!workerTaskError)));
  const isManagedWorkerThread =
    workerTask !== undefined || workerLookupUnresolved;
  const allowFileUploads =
    !isManagedWorkerThread && hasPermission(user, PERMISSIONS.THREADS_WRITE);
  const { data: workerTasks } = useThreadCoordinationTasks(
    workerDataEnabled && !isManagedWorkerThread ? threadId : undefined,
  );
  const parentThreadId = workerTask?.task.parent_thread_id;
  const workerStatus = workerTask?.task.status;
  const workerSettled =
    workerStatus === "succeeded" || workerStatus === "failed";
  const workerAuthorizationRequired =
    workerTask?.authorization_required === true;
  const canRenewWorkerAuthorization = hasPermission(
    user,
    PERMISSIONS.RUNS_CREATE,
  );
  const canCreateRuns =
    canRenewWorkerAuthorization &&
    !workerLookupUnresolved &&
    !workerAuthorizationRequired &&
    workerStatus !== "cancelled" &&
    workerStatus !== "cancelling";
  // Only initial creation assigns membership. Later turns respect moves.
  const projectParam = isNewThread
    ? (inlineProjectId ?? searchParams.get("project"))
    : null;
  // `isNewThread` tracks whether the backend has the thread yet — gates the
  // SDK's history fetch (see issue #2746).  `isWelcomeMode` is the visual
  // welcome layout (centered input, hero, quick actions); we flip it to false
  // the moment the user submits so the UI animates immediately, even though
  // `isNewThread` stays true until the backend actually creates the thread.
  const [showWelcome, setShowWelcome] = useState(isNewThread);
  const isWelcomeMode = !inlineProjectId && showWelcome;
  const compact = !!inlineProjectId && isNewThread && showWelcome;
  const queryClient = useQueryClient();
  const refreshProjectThreads = useCallback(() => {
    if (inlineProjectId) {
      void queryClient.invalidateQueries({
        queryKey: [...PROJECTS_QUERY_KEY, "threads", inlineProjectId],
      });
    }
  }, [inlineProjectId, queryClient]);
  const onMaterialize = useCallback(
    (id: string) => {
      // A router navigation would remount the stream during its first turn.
      if (!inlineProjectId) history.replaceState(null, "", pathOfThread(id));
      setThreadId(id);
      setIsNewThread(false);
      refreshProjectThreads();
    },
    [inlineProjectId, setThreadId, setIsNewThread, refreshProjectThreads],
  );
  const refreshWorkerTasks = useCallback(() => {
    void queryClient.invalidateQueries({
      queryKey: COORDINATION_TASKS_QUERY_KEY,
    });
  }, [queryClient]);
  const renewWorkerAuthorization = useMutation({
    mutationFn: authorizeCoordinationTask,
    retry: false,
    onError: () => toast.error(t.coordinationTasks.actionFailed),
    onSettled: () =>
      queryClient.invalidateQueries({ queryKey: COORDINATION_TASKS_QUERY_KEY }),
  });
  const [settings, setSettings] = useThreadSettings(threadId);
  const runContext = useMemo(() => {
    const client = settings.context.client as AgentClientContext | undefined;
    return {
      ...settings.context,
      client: {
        ...client,
        capabilities: {
          ...client?.capabilities,
          clarification_uploads: allowFileUploads,
        },
      },
    };
  }, [settings.context, allowFileUploads]);
  const modelControl = useModelControl(
    `${user?.id ?? "anonymous"}:${threadId}`,
    locale,
  );
  const prepareModelControl = modelControl.prepare;
  const [modelChoiceSummary, setModelChoiceSummary] = useState("");
  useEffect(() => setModelChoiceSummary(""), [threadId, user?.id]);
  const [localSettings, setLocalSettings] = useLocalSettings();
  const { enabled: browserControlEnabled } = useBrowserControlEnabled();
  const { tokenUsageEnabled } = useModels();
  const threadTokenUsage = useThreadTokenUsage(
    isNewThread || isMock ? undefined : threadId,
    { enabled: !isMock },
  );
  const threadMetadata = useThreadMetadata(threadId, {
    enabled: !isNewThread && !isMock,
    isMock,
  });
  // Project chats stay mounted while another tab is visible.
  const markThreadRead = useMarkOpenThreadRead(threadId, {
    enabled:
      isVisible && !isNewThread && !isMock && threadMetadata.data != null,
  });
  // Lifecycle lines of schedules created in this chat ("Paused by agent",
  // "Finished"); they stay after the task is deleted.
  const scheduledTaskEvents = useThreadScheduledTaskEvents(threadId, {
    isNewThread,
    enabled: !isMock,
  });
  const branchThread = useBranchThread();
  const backendTokenUsage = threadTokenUsageToTokenUsage(threadTokenUsage.data);
  const contextUsage = selectContextUsage(threadTokenUsage.data);
  const contextUsageBreakdown = selectContextUsageBreakdown(
    threadTokenUsage.data,
  );
  const [mounted, setMounted] = useState(false);
  useSpecificChatMode();

  useEffect(() => {
    setMounted(true);
  }, []);

  // Keep welcome layout in sync when navigating between threads (sidebar
  // clicks, "new chat" button).  Submitting in /chats/new flips the layout
  // via onSend below — `isNewThread` stays true until onStart, so this effect
  // is harmless during the submit transition.
  useEffect(() => {
    setShowWelcome(isNewThread);
  }, [isNewThread]);

  const { showNotification } = useNotification();
  const { scopeSelectionEnabled } = useKnowledgeBaseEnabled();
  const selectorVisible =
    scopeSelectionEnabled && env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY !== "true";
  const [knowledgeScope, setKnowledgeScope] =
    useState<KnowledgeScopeSelection | null>(null);
  const previousConversationRef = useRef({ threadId, isNewThread });

  useEffect(() => {
    setKnowledgeScope((current) => {
      if (!selectorVisible) return null;
      return current ?? ALL_KNOWLEDGE_SCOPE;
    });
  }, [selectorVisible]);

  useEffect(() => {
    const previous = previousConversationRef.current;
    if (
      previous.threadId !== threadId ||
      previous.isNewThread !== isNewThread
    ) {
      const isNewThreadRouteReplacement = previous.isNewThread && !isNewThread;
      if (!isNewThreadRouteReplacement) {
        setKnowledgeScope(selectorVisible ? ALL_KNOWLEDGE_SCOPE : null);
      }
    }
    previousConversationRef.current = { threadId, isNewThread };
  }, [isNewThread, selectorVisible, threadId]);

  const currentKnowledgeScopeSnapshot = useMemo(
    () =>
      selectorVisible && knowledgeScope
        ? buildKnowledgeScopeSnapshot(knowledgeScope)
        : null,
    [knowledgeScope, selectorVisible],
  );

  const {
    thread,
    pendingUsageMessages,
    sendMessage,
    sendInput,
    runInputs,
    canSendInput,
    activeRunId,
    activeRunStartedAt,
    regenerateMessage,
    editAndRegenerateMessage,
    isUploading,
    isHistoryLoading,
    isStreamActive,
    hasMoreHistory,
    loadMoreHistory,
    approvalRequests: streamApprovals,
    hasPendingApproval: streamHasPendingApproval,
    submitHitlApproval,
    waitingForInputRunIds,
  } = useThreadStream({
    threadId: isNewThread ? undefined : threadId,
    displayThreadId: threadId,
    hiddenFromThreadLists: workerTask !== undefined,
    ...(workerTask?.assignment?.assistant_id
      ? { assistantId: workerTask.assignment.assistant_id }
      : {}),
    context: runContext,
    isMock,
    // onSend only animates the UI; do NOT flip `isNewThread` here — the
    // LangGraph SDK eagerly fetches /history the moment it receives a
    // thread id and assumes the thread exists on the backend (issue #2746).
    onSend: () => {
      setShowWelcome(false);
    },
    onStart: onMaterialize,
    onFinish: (state) => {
      refreshProjectThreads();
      if (isManagedWorkerThread) refreshWorkerTasks();
      // A run in this thread ended (a send, or a joined scheduled run) while
      // it is open: it has been read.
      markThreadRead();
      if (document.hidden || !document.hasFocus()) {
        const lastMessage = state.messages.at(-1);
        showNotification(state.title, {
          body: notificationBody(
            lastMessage ? textOfMessage(lastMessage) : null,
          ),
        });
      }
    },
    restInterrupts: threadMetadata.data?.interrupts,
    restInterruptsLoading: threadMetadata.isLoading,
    restInterruptsError: threadMetadata.isError,
    restInterruptsUpdatedAt: threadMetadata.dataUpdatedAt,
  });

  useMarkOpenSidebarResult(
    isNewThread || isMock ? null : threadId,
    threadMetadata.data,
    !isHistoryLoading && !thread.isLoading,
    thread.messages,
    scheduledTaskEvents.data,
  );

  const hasThreadMessages = thread.messages.length > 0;
  const workerExecution = workerTask?.execution;
  const workerRunId = workerExecution?.run_id;
  // The task can acknowledge an input before its next run is admitted.
  useEffect(() => {
    if (workerRunId) invalidateWorkerThreadQueries(queryClient, threadId);
  }, [queryClient, threadId, workerRunId, workerExecution?.status]);
  const pendingWorkerInput = workerExecution?.pending_input;
  const { approvalRequests, approvalExecutionId } = workerApprovalState(
    workerExecution,
    streamApprovals,
  );
  const hasPendingApproval =
    streamHasPendingApproval || approvalRequests.length > 0;
  const workerDrafts = useWorkerDrafts();
  const canReply = canCreateRuns && !hasPendingApproval;
  const viewingSearchResult = !!searchParams.get("message");
  const { activeRequestId, needsReply: workerNeedsReply } = useMemo(
    () =>
      workerReplyState(
        canReply ? workerTask : undefined,
        viewingSearchResult ? [] : thread.messages,
      ),
    [canReply, workerTask, thread.messages, viewingSearchResult],
  );
  const hasOpenHumanInputCard = useMemo(
    () =>
      isManagedWorkerThread
        ? !!activeRequestId
        : hasOpenHumanInputRequest(
            thread.messages,
            (message) => !isHiddenFromUIMessage(message),
          ),
    [activeRequestId, isManagedWorkerThread, thread.messages],
  );
  const workerExecutionError = workerTask?.waiting_for_input
    ? undefined
    : workerExecution?.error;
  // A schedule_task result refreshes the header button and cards at once.
  useScheduleToolResultRefresh(isMock ? null : threadId, thread.messages);

  useEffect(() => {
    if (
      !isNewThread &&
      !isMock &&
      !isManagedWorkerThread &&
      threadMetadata.data === null &&
      !threadMetadata.isLoading &&
      !threadMetadata.isFetching &&
      !isHistoryLoading &&
      !hasMoreHistory &&
      !hasThreadMessages
    ) {
      if (inlineProjectId) resetToNewThread();
      else router.replace("/workspace/chats/new");
    }
  }, [
    hasMoreHistory,
    hasThreadMessages,
    inlineProjectId,
    isHistoryLoading,
    isManagedWorkerThread,
    isMock,
    isNewThread,
    resetToNewThread,
    router,
    threadMetadata.data,
    threadMetadata.isFetching,
    threadMetadata.isLoading,
  ]);

  // Born assigned: pre-create the thread row with its project so the sidebar
  // lists it under the project immediately. Idempotent server-side on
  // `thread_id`, so retrying the same first message (same `threadId` while
  // `isNewThread`) reuses the existing row instead of double-creating. This
  // is the sole membership channel — run requests never carry the project
  // key.
  //
  // Also runs before InputBox issues a `/goal <condition>` PUT (via
  // `onPrepareThread`): the goal endpoint materializes a missing thread row
  // itself, and an unassigned row would make this later idempotent create a
  // membership no-op.
  const ensureProjectThread = useCallback(async () => {
    if (!projectParam) {
      return;
    }
    try {
      const created = await createThread(threadId, projectParam);
      // Keep confirmed membership available while the first metadata read is pending
      // or fails after the composer materializes this new project thread.
      queryClient.setQueryData(
        ["thread", "metadata", threadId, false],
        created,
      );
      void queryClient.invalidateQueries({
        queryKey: INFINITE_THREADS_QUERY_KEY_PREFIX,
      });
    } catch (error) {
      // Any failure (e.g. the project was deleted/archived between page load
      // and submit): do NOT submit unassigned. Reject so PromptInput keeps
      // the composer's text for a retry; the send in-flight guard is never
      // engaged on this path, so retrying works immediately.
      toast.error(t.projects.projectUnavailable);
      throw error;
    }
  }, [threadId, projectParam, queryClient, t]);

  // Submission fence. The cleanup runs when `threadId` changes (conversation
  // switch on a persisted page — sidebar navigation keeps this component
  // mounted), when the new-chat project scope changes (the sidebar "New
  // chat" link can drop `?project=` without a pathname change), when the
  // worker task changes, or on unmount. A stale project pre-create must
  // not start a run in the abandoned conversation, and a late worker
  // receipt must not rewrite the new URL or clear the new composer.
  const submissionEpochRef = useRef(0);
  const workerFollowUp = useRef<Promise<unknown> | null>(null);
  const [workerFollowUpBusy, setWorkerFollowUpBusy] = useState(false);
  useEffect(() => {
    setWorkerFollowUpBusy(false);
    return () => {
      submissionEpochRef.current += 1;
      workerFollowUp.current = null;
    };
  }, [threadId, projectParam, workerTask?.task.id, user?.id]);

  const [workerReplyBusy, setWorkerReplyBusy] = useState(false);
  const workerReplyAttempts = useRef(
    new Map<
      string,
      {
        value: string;
        requestId: string;
        expectedInterruptId?: string;
        pending: boolean;
      }
    >(),
  );

  async function resumeWorkerReply(
    value: string,
    expectedInterruptId?: string,
  ) {
    if (!canReply || !workerTask?.waiting_for_input || !workerExecution?.id) {
      throw new Error("Worker reply is unavailable");
    }
    const pauseKey = workerPauseKey(workerTask.task.id, workerExecution);
    const previous = workerReplyAttempts.current.get(pauseKey);
    if (previous?.pending) {
      throw new Error("A worker reply is pending");
    }
    const attempt =
      previous?.value === value &&
      previous.expectedInterruptId === expectedInterruptId
        ? previous
        : {
            value,
            requestId: uuid(),
            expectedInterruptId,
            pending: false,
          };
    workerReplyAttempts.current.set(pauseKey, attempt);
    attempt.pending = true;
    setWorkerReplyBusy(true);
    try {
      await resumeCoordinationTask(workerTask.task.id, {
        value,
        requestId: attempt.requestId,
        expectedExecutionId: workerExecution.id,
        expectedInterruptId: attempt.expectedInterruptId,
      });
      workerReplyAttempts.current.delete(pauseKey);
    } catch (error) {
      toast.error(t.coordinationTasks.actionFailed);
      throw error;
    } finally {
      attempt.pending = false;
      setWorkerReplyBusy(false);
      refreshWorkerTasks();
      invalidateWorkerThreadQueries(queryClient, threadId);
    }
  }

  const handleSubmit = useCallback(
    async (message: PromptInputMessage, options?: InputBoxSubmitOptions) => {
      const onSent = () => {
        const url = new URL(window.location.href);
        url.searchParams.delete("message");
        url.searchParams.delete("message_seq");
        history.replaceState(
          null,
          "",
          `${url.pathname}${url.search}${url.hash}`,
        );
        options?.onSent?.();
      };

      const submissionEpoch = submissionEpochRef.current;
      setModelChoiceSummary("");
      if (isManagedWorkerThread) {
        if (
          !canCreateRuns ||
          !workerTask ||
          workerTask.waiting_for_input ||
          workerFollowUp.current
        ) {
          throw new Error("Worker follow-up is unavailable");
        }
        const attempt = submitCoordinationInput(workerTask.task.id, {
          content: message.text,
          requestId: options?.workerRequestId ?? uuid(),
        });
        workerFollowUp.current = attempt;
        setWorkerFollowUpBusy(true);
        try {
          const receipt = await attempt;
          expectInput(workerTask.task.id, receipt.sequence);
        } catch (error) {
          if (workerFollowUp.current === attempt)
            toast.error(t.coordinationTasks.actionFailed);
          throw error;
        } finally {
          if (workerFollowUp.current === attempt) {
            workerFollowUp.current = null;
            setWorkerFollowUpBusy(false);
          }
          refreshWorkerTasks();
          invalidateWorkerThreadQueries(queryClient, threadId);
        }
        if (submissionEpochRef.current !== submissionEpoch) {
          // Retire only the old draft. PromptInput now belongs to another chat.
          options?.onSent?.();
          throw new Error("thread-submission-stale");
        }
        onSent();
        return;
      }
      const choice = await prepareModelControl(message.text);
      const modelInput = modelTaskInput(
        message.text,
        choice,
        options?.additionalKwargs,
      );
      if (submissionEpochRef.current !== submissionEpoch)
        throw new Error("thread-submission-stale");
      const runModelContext: Record<string, unknown> = {};
      if (choice?.model_name) {
        if (choice.scope === "task") {
          if (
            (options?.resolvedSelection?.mode ?? settings.context.mode) !==
            "ultra"
          ) {
            toast.error(
              locale.startsWith("zh")
                ? "当前未启用子任务，请先启用 Ultra 模式。"
                : "Subtasks are disabled. Enable Ultra mode first.",
            );
            throw new Error("subtasks-disabled");
          }
          runModelContext.subagent_model_name = choice.model_name;
        } else {
          runModelContext.model_name = choice.model_name;
          runModelContext.model_selection_requested = choice.model_name;
        }
      }
      await ensureProjectThread();
      // Conversation switched (or the page unmounted) while the project
      // pre-create was pending: drop the submission. Reject silently — the
      // user has already moved on, so a toast would land on the new
      // conversation — and PromptInput keeps the current composer text.
      if (submissionEpochRef.current !== submissionEpoch) {
        throw new Error("thread-submission-stale");
      }
      if (
        choice?.scope === "conversation" &&
        !modelInput.text &&
        message.files.length === 0 &&
        isNewThread &&
        !projectParam
      ) {
        await createThread(threadId);
        if (submissionEpochRef.current !== submissionEpoch)
          throw new Error("thread-submission-stale");
      }
      if (choice?.model_name) {
        if (choice.scope === "conversation")
          try {
            selectThreadModel(threadId, choice.model_name);
          } catch (error) {
            toast.error(
              locale.startsWith("zh")
                ? "无法在浏览器保存本对话的默认模型，请检查存储权限。"
                : "Unable to save this conversation's default model. Check browser storage permissions.",
            );
            throw error;
          }
        const label =
          choice.candidates.find((item) => item.name === choice.model_name)
            ?.label ?? choice.model_name;
        const scopeLabel = locale.startsWith("zh")
          ? ({
              task: "本次子任务",
              turn: "仅本次主任务",
              conversation: "本对话默认模型",
            } as const)
          : ({
              task: "This subtask",
              turn: "This turn only",
              conversation: "Conversation default",
            } as const);
        setModelChoiceSummary(`${scopeLabel[choice.scope!]} · ${label}`);
      } else setModelChoiceSummary("");
      const scopedOptions = currentKnowledgeScopeSnapshot
        ? {
            ...options,
            additionalKwargs: {
              ...options?.additionalKwargs,
              [KNOWLEDGE_SCOPE_KEY]: currentKnowledgeScopeSnapshot,
            },
          }
        : options;
      if (
        choice?.scope === "turn" &&
        !modelInput.text &&
        message.files.length === 0
      ) {
        toast.info(
          locale.startsWith("zh")
            ? "请补充这次需要处理的任务。"
            : "Please include the task to run with this model.",
        );
        throw new Error("model-task-missing");
      }
      if (
        choice?.scope === "conversation" &&
        !modelInput.text &&
        message.files.length === 0
      ) {
        if (isNewThread) {
          onMaterialize(threadId);
        }
        options?.onSent?.();
        toast.success(
          locale.startsWith("zh")
            ? "已设置本对话的默认模型。"
            : "Conversation default model saved.",
        );
        return;
      }
      const executionOptions = {
        ...scopedOptions,
        onSent,
        additionalKwargs: {
          ...scopedOptions?.additionalKwargs,
          ...modelInput.additionalKwargs,
        },
      };
      const sendPromise = sendMessage(
        threadId,
        { ...message, text: modelInput.text },
        runModelContext,
        executionOptions,
      );
      if (message.files.length > 0) {
        return sendPromise;
      }
      void sendPromise;
    },
    [
      canCreateRuns,
      currentKnowledgeScopeSnapshot,
      isManagedWorkerThread,
      expectInput,
      queryClient,
      refreshWorkerTasks,
      sendMessage,
      threadId,
      ensureProjectThread,
      prepareModelControl,
      settings.context.mode,
      locale,
      isNewThread,
      projectParam,
      onMaterialize,
      t.coordinationTasks.actionFailed,
      workerTask,
    ],
  );

  async function handleSubmitHumanInput(
    request: HumanInputRequest,
    response: HumanInputResponse,
  ) {
    if (!canCreateRuns) return false;
    const text = buildHumanInputResponseText(request, response);
    if (isManagedWorkerThread) {
      if (request.request_id !== activeRequestId) return false;
      try {
        await resumeWorkerReply(text, request.request_id);
        return true;
      } catch {
        return false;
      }
    }
    let sent = false;
    await sendMessage(
      threadId,
      {
        text,
        files: [],
      },
      undefined,
      {
        additionalKwargs: {
          hide_from_ui: true,
          human_input_response: response,
          ...(currentKnowledgeScopeSnapshot
            ? { [KNOWLEDGE_SCOPE_KEY]: currentKnowledgeScopeSnapshot }
            : {}),
        },
        onSent: () => {
          sent = true;
        },
      },
    );
    return sent;
  }
  const handleSubmitApproval = useCallback(
    (
      request: (typeof approvalRequests)[number],
      responses: Parameters<typeof submitHitlApproval>[2],
    ) => canCreateRuns && submitHitlApproval(threadId, request, responses),
    [canCreateRuns, submitHitlApproval, threadId],
  );
  const handleStop = useCallback(async () => {
    if (!isManagedWorkerThread) {
      await thread.stop();
      return;
    }
    try {
      const { task } =
        workerTask ?? (await getCoordinationTaskByThread(threadId));
      await cancelCoordinationTask(task.id, task.revision);
    } catch {
      toast.error(t.coordinationTasks.actionFailed);
    } finally {
      refreshWorkerTasks();
      invalidateWorkerThreadQueries(queryClient, threadId);
    }
  }, [
    isManagedWorkerThread,
    queryClient,
    refreshWorkerTasks,
    t.coordinationTasks.actionFailed,
    thread,
    threadId,
    workerTask,
  ]);
  const handleRegenerate = useCallback(
    (messageId: string, supersededMessageIds: string[]) =>
      regenerateMessage(threadId, messageId, supersededMessageIds),
    [regenerateMessage, threadId],
  );
  const handleEditAndRegenerate = useCallback(
    (
      messageId: string,
      replacementText: string,
      workerReferences?: WorkerReferencePayload[],
    ) =>
      editAndRegenerateMessage(
        threadId,
        messageId,
        replacementText,
        currentKnowledgeScopeSnapshot
          ? { [KNOWLEDGE_SCOPE_KEY]: currentKnowledgeScopeSnapshot }
          : undefined,
        workerReferences,
      ),
    [currentKnowledgeScopeSnapshot, editAndRegenerateMessage, threadId],
  );
  const handleBranchTurn = useCallback(
    async (messageId: string, messageIds: string[]) => {
      if (
        isNewThread ||
        isMock ||
        env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY === "true"
      ) {
        return;
      }

      try {
        const response = await branchThread.mutateAsync({
          threadId,
          messageId,
          messageIds,
        });
        toast.success(t.conversation.branchCreated);
        router.push(`/workspace/chats/${response.thread_id}`);
      } catch (error) {
        toast.error(
          error instanceof Error ? error.message : t.conversation.branchFailed,
        );
      }
    },
    [branchThread, isMock, isNewThread, router, t, threadId],
  );

  const tokenUsageInlineMode = tokenUsageEnabled
    ? localSettings.tokenUsage.inlineMode
    : "off";
  const hasTodos = (thread.values.todos?.length ?? 0) > 0;
  const browserEnabled = !isNewThread && !isMock && browserControlEnabled;
  const { activeGoal, hasGoal, goalOutcome, setLocalGoal } = useActiveGoal(
    threadId,
    thread.values.goal,
    thread.values.goal_outcome,
    thread.messages,
  );

  // Project affiliation chip: shown once the materialized thread's metadata
  // carries `deerflow_project_id` (written by the create/move endpoints and
  // exposed here read-only).
  const affiliatedProjectId =
    !isNewThread && !isMock && threadMetadata.data
      ? projectIdOfThread(threadMetadata.data)
      : null;
  // A goal blocks edit-and-rerun server-side; show the pencil locked.
  const editBase =
    !isManagedWorkerThread &&
    !isNewThread &&
    !isMock &&
    env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY !== "true" &&
    !isUploading &&
    !thread.isLoading &&
    !branchThread.isPending &&
    !hasOpenHumanInputCard &&
    !hasPendingApproval;

  const chat = (
    <ThreadContext.Provider value={{ thread, isMock }}>
      <SidecarProvider
        parentThreadId={threadId}
        context={settings.context}
        isMock={isMock}
      >
        <ChatBox
          threadId={threadId}
          browserEnabled={browserEnabled}
          workerTasks={workerTasks}
          allowWorkerReferences={!isManagedWorkerThread}
        >
          <div className="relative flex size-full min-h-0 justify-between">
            <header
              className={cn(
                "absolute top-0 right-0 left-0 flex h-12 shrink-0 items-center gap-2 px-2 sm:px-4",
                compact && "hidden",
                isWelcomeMode
                  ? "bg-background/0 z-40 backdrop-blur-none"
                  : "bg-background/80 z-30 shadow-xs backdrop-blur",
              )}
            >
              {!isMock && !inlineProjectId && (
                <WorkspaceSidebarTrigger className="md:hidden" />
              )}
              <div className="flex min-w-0 flex-1 items-center gap-2 text-sm font-medium">
                {parentThreadId && (
                  <Link
                    href={pathOfThread(parentThreadId)}
                    title={t.coordinationTasks.back}
                    aria-label={t.coordinationTasks.back}
                    className="hover:bg-muted flex shrink-0 items-center gap-1 rounded-full border px-2 py-1 text-xs"
                  >
                    <ArrowLeft className="size-3" />
                    <span className="hidden sm:inline">
                      {t.coordinationTasks.back}
                    </span>
                  </Link>
                )}
                {inlineProjectId ? (
                  <Link
                    href={pathOfThread(threadId)}
                    className="hover:bg-muted flex min-w-0 items-center gap-2 rounded-md p-2"
                    aria-label={t.projects.openChat}
                  >
                    <Expand className="size-4 shrink-0" />
                    <span className="truncate">
                      {threadMetadata.data?.values?.title ??
                        thread.values.title ??
                        t.projects.openChat}
                    </span>
                  </Link>
                ) : (
                  <ThreadTitle
                    threadId={threadId}
                    thread={thread}
                    canonicalTitle={threadMetadata.data?.values?.title}
                  />
                )}
                {!isNewThread &&
                  !isMock &&
                  env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY !== "true" && (
                    <ThreadArchiveStatus
                      threadId={threadId}
                      metadata={threadMetadata.data?.metadata}
                    />
                  )}
                {affiliatedProjectId && !inlineProjectId && (
                  <ProjectAffiliationBadge projectId={affiliatedProjectId} />
                )}
              </div>
              <div
                className={cn(
                  "flex shrink-0 items-center gap-2",
                  inlineProjectId && "@max-lg:hidden",
                )}
              >
                {!isNewThread &&
                  !isMock &&
                  env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY !== "true" && (
                    <ThreadBackgroundTasks threadId={threadId} />
                  )}
                {!isNewThread &&
                  !isMock &&
                  env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY !== "true" && (
                    <ThreadSubagentBatches threadId={threadId} />
                  )}
                {!isNewThread && !isMock && (
                  <ThreadScheduledTasksButton threadId={threadId} />
                )}
                {tokenUsageEnabled ? (
                  <TokenUsageIndicator
                    threadId={isNewThread || isMock ? undefined : threadId}
                    isStreamActive={isStreamActive}
                    backendUsage={backendTokenUsage}
                    contextUsage={contextUsage}
                    enabled={tokenUsageEnabled}
                    messages={thread.messages}
                    pendingMessages={pendingUsageMessages}
                    preferences={localSettings.tokenUsage}
                    onPreferencesChange={(preferences) =>
                      setLocalSettings("tokenUsage", preferences)
                    }
                  />
                ) : (
                  <ContextUsageBadge contextUsage={contextUsage} />
                )}
                <ThreadWorkersTrigger />
                <SidecarTrigger />
                {browserEnabled && <BrowserTrigger />}
                <ExportTrigger threadId={threadId} />
                <ThreadExtensionActions threadId={threadId} />
                <ArtifactTrigger />
              </div>
            </header>
            <main className="flex min-h-0 max-w-full grow flex-col">
              <div
                className={cn(
                  "flex min-h-0 flex-1 justify-center",
                  compact && "hidden",
                )}
              >
                <MessageList
                  activeRunId={activeRunId}
                  activeRunStartedAt={activeRunStartedAt}
                  archiveDownloadsEnabled={
                    isNewThread || isMock || threadMetadata.data != null
                  }
                  className={cn("size-full", !isWelcomeMode && "pt-10")}
                  testId="main-message-list"
                  threadId={threadId}
                  thread={thread}
                  scheduledTaskEvents={scheduledTaskEvents.data}
                  enableConversationOutline
                  enableConversationQuotes={!isManagedWorkerThread}
                  paddingBottom={MESSAGE_LIST_DEFAULT_PADDING_BOTTOM}
                  hasMoreHistory={hasMoreHistory}
                  loadMoreHistory={loadMoreHistory}
                  isHistoryLoading={isHistoryLoading}
                  tokenUsageInlineMode={tokenUsageInlineMode}
                  approvalRequests={approvalRequests}
                  approvalExecutionId={approvalExecutionId}
                  approvalMetadataLoading={
                    hasPendingApproval && approvalRequests.length === 0
                  }
                  approvalMetadataError={
                    hasPendingApproval &&
                    approvalRequests.length === 0 &&
                    threadMetadata.isError
                  }
                  onReloadApprovalMetadata={() => threadMetadata.refetch()}
                  waitingForInputRunIds={waitingForInputRunIds}
                  onSubmitApproval={
                    !canCreateRuns ? undefined : handleSubmitApproval
                  }
                  canRegenerate={
                    !isManagedWorkerThread &&
                    !isNewThread &&
                    !isMock &&
                    env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY !== "true" &&
                    !isUploading &&
                    !thread.isLoading &&
                    !hasPendingApproval
                  }
                  onRegenerateMessage={
                    isManagedWorkerThread ? undefined : handleRegenerate
                  }
                  canEdit={editBase && !hasGoal}
                  editLockedByGoal={editBase && hasGoal}
                  onEditAndRegenerateMessage={
                    isManagedWorkerThread ? undefined : handleEditAndRegenerate
                  }
                  activeHumanInputRequestId={activeRequestId}
                  allowFileUploads={allowFileUploads}
                  onSubmitHumanInput={
                    !canCreateRuns ||
                    (isManagedWorkerThread && !activeRequestId) ||
                    isMock ||
                    env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY === "true"
                      ? undefined
                      : handleSubmitHumanInput
                  }
                  canBranch={
                    !isNewThread &&
                    !isMock &&
                    env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY !== "true" &&
                    !isUploading &&
                    !thread.isLoading &&
                    !branchThread.isPending &&
                    !hasPendingApproval
                  }
                  onBranchTurn={handleBranchTurn}
                />
              </div>
              <div
                className={cn(
                  "right-0 bottom-0 left-0 z-30 flex justify-center px-3 sm:px-4",
                  isWelcomeMode ? "absolute" : "relative shrink-0 pb-4",
                  inlineProjectId && "pb-6",
                  compact && "px-0 pb-0 sm:px-0",
                )}
              >
                <div
                  className={cn(
                    "relative w-full",
                    isWelcomeMode &&
                      "-translate-y-[calc(50vh-48px)] sm:-translate-y-[calc(50vh-96px)]",
                    isWelcomeMode
                      ? "max-w-(--container-width-sm)"
                      : "max-w-(--container-width-md)",
                  )}
                >
                  {(hasGoal || goalOutcome !== null || hasTodos) && (
                    <div
                      className={cn(
                        "right-0 left-0 z-0",
                        isWelcomeMode ? "absolute -top-4" : "relative",
                      )}
                    >
                      <div
                        className={cn(
                          "right-0 bottom-0 left-0 flex flex-col",
                          isWelcomeMode ? "absolute" : "relative",
                        )}
                      >
                        <GoalStatus
                          goal={activeGoal}
                          outcome={goalOutcome}
                          isRunning={thread.isLoading}
                          hasOpenHumanInputCard={hasOpenHumanInputCard}
                          hasPendingApproval={hasPendingApproval}
                          approvalMetadataError={
                            hasPendingApproval &&
                            approvalRequests.length === 0 &&
                            threadMetadata.isError
                          }
                        />
                        {hasTodos && (
                          <TodoList
                            className="bg-background/5"
                            todos={thread.values.todos ?? []}
                            hidden={false}
                          />
                        )}
                      </div>
                    </div>
                  )}
                  {!isManagedWorkerThread && modelControl.request && (
                    <div className="mb-3" data-testid="model-selection-card">
                      <HumanInputCard
                        request={modelControl.request}
                        onSubmit={(response) => modelControl.choose(response)}
                      />
                    </div>
                  )}
                  {modelChoiceSummary && (
                    <p
                      className="text-muted-foreground mb-2 text-sm"
                      data-testid="model-selection-applied"
                    >
                      {modelChoiceSummary}
                    </p>
                  )}
                  {workerTask?.authorization_required && (
                    <div className="mb-2">
                      <WorkerAuthorizationAlert
                        canRenew={canRenewWorkerAuthorization}
                        busy={renewWorkerAuthorization.isPending}
                        onRenew={() =>
                          renewWorkerAuthorization.mutate(workerTask.task.id)
                        }
                      />
                    </div>
                  )}
                  {mounted ? (
                    <div className="w-full">
                      {workerTask && (workerTaskError ?? taskInputsError) && (
                        <div
                          role="alert"
                          className="text-muted-foreground mb-2 flex items-center gap-2 px-3 text-sm"
                        >
                          {t.coordinationTasks.loadFailed}
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            onClick={() =>
                              void (workerTaskError
                                ? refreshSummary()
                                : refreshInputs())
                            }
                          >
                            {t.coordinationTasks.retry}
                          </Button>
                        </div>
                      )}
                      <ThreadRunInputs
                        inputs={runInputs}
                        taskInputs={taskInputs}
                        threadId={isNewThread || isMock ? undefined : threadId}
                        isRunning={thread.isLoading}
                        canCreate={
                          canCreateRuns && !workerTask?.waiting_for_input
                        }
                        canCancel={canStopStreaming}
                      />
                      {workerSettled &&
                        canCreateRuns &&
                        !thread.isLoading &&
                        !hasPendingApproval && (
                          <p className="text-muted-foreground mb-2 px-3 text-xs">
                            {t.coordinationTasks.sendingReopensWorker}
                          </p>
                        )}
                      {workerExecutionError && (
                        <p
                          role="alert"
                          className="text-destructive mb-2 px-3 text-sm break-words"
                        >
                          {workerExecutionError}
                        </p>
                      )}
                      {workerNeedsReply && workerTask ? (
                        <WorkerComposer
                          item={workerTask}
                          draftState={workerDrafts}
                          busy={
                            isUploading || isHistoryLoading || workerReplyBusy
                          }
                          onSubmit={(message) =>
                            resumeWorkerReply(
                              message,
                              pendingWorkerInput?.interrupt_id ??
                                pendingWorkerInput?.request?.request_id,
                            )
                          }
                        />
                      ) : (
                        <InputBox
                          className={cn(
                            "bg-background/5 w-full",
                            isWelcomeMode && "-translate-y-2 sm:-translate-y-4",
                          )}
                          isWelcomeMode={isWelcomeMode || compact}
                          showWelcomeSuggestions={!inlineProjectId}
                          threadId={threadId}
                          managedWorkerMode={isManagedWorkerThread}
                          workerTaskId={workerTask?.task.id}
                          projectId={
                            isManagedWorkerThread
                              ? undefined
                              : (projectParam ?? affiliatedProjectId)
                          }
                          draftThreadId={
                            isNewThread
                              ? inlineProjectId
                                ? `project:${inlineProjectId}:new`
                                : "new"
                              : threadId
                          }
                          knowledgeScopeControl={
                            !isManagedWorkerThread &&
                            selectorVisible &&
                            knowledgeScope ? (
                              <KnowledgeScopeSelector
                                agentName="lead_agent"
                                disabled={
                                  thread.isLoading ||
                                  isUploading ||
                                  hasPendingApproval
                                }
                                selection={knowledgeScope}
                                onChange={setKnowledgeScope}
                              />
                            ) : undefined
                          }
                          autoFocus={isWelcomeMode}
                          status={
                            thread.error
                              ? "error"
                              : thread.isLoading
                                ? "streaming"
                                : "ready"
                          }
                          context={settings.context}
                          extraHeader={
                            isWelcomeMode &&
                            !hasGoal &&
                            !hasTodos && (
                              <Welcome mode={settings.context.mode} />
                            )
                          }
                          disabled={
                            isMock ||
                            env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY === "true" ||
                            isUploading ||
                            (!isManagedWorkerThread && modelControl.busy) ||
                            (!isNewThread && isHistoryLoading) ||
                            hasPendingApproval
                          }
                          inputLocked={
                            hasPendingApproval ||
                            workerFollowUpBusy ||
                            workerAuthorizationRequired ||
                            workerTask?.waiting_for_input
                          }
                          contextUsageBreakdown={contextUsageBreakdown}
                          contextUsageEnabled={tokenUsageEnabled}
                          onContextUsageOpen={() => {
                            void threadTokenUsage.refetch();
                          }}
                          onContextChange={(context, options) => {
                            if (options?.automatic)
                              resolveThreadContext(threadId, context);
                            else setSettings("context", context);
                          }}
                          onGoalChange={setLocalGoal}
                          onPrepareThread={ensureProjectThread}
                          onReferenceFileAttached={() => {
                            if (!isNewThread) return;
                            onMaterialize(threadId);
                          }}
                          onSubmit={handleSubmit}
                          onBusySubmit={
                            canSendInput &&
                            canCreateRuns &&
                            !workerTask?.waiting_for_input
                              ? sendInput
                              : undefined
                          }
                          onStop={handleStop}
                          canStopStreaming={canStopStreaming}
                          canCreateRuns={canCreateRuns}
                        />
                      )}
                    </div>
                  ) : (
                    <div
                      aria-hidden="true"
                      className={cn(
                        "bg-background/5 h-32 w-full rounded-2xl",
                        isWelcomeMode && "-translate-y-2 sm:-translate-y-4",
                      )}
                    />
                  )}
                  {env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY === "true" && (
                    <div className="text-muted-foreground/67 w-full translate-y-12 text-center text-xs">
                      {t.common.notAvailableInDemoMode}
                    </div>
                  )}
                </div>
              </div>
            </main>
          </div>
        </ChatBox>
      </SidecarProvider>
    </ThreadContext.Provider>
  );
  if (!inlineProjectId) return chat;
  return (
    <section
      className={
        compact
          ? "min-h-36"
          : "@container h-[clamp(24rem,calc(100dvh-16rem),50rem)] overflow-hidden rounded-xl border"
      }
    >
      {chat}
    </section>
  );
}

/**
 * Small chip in the chat header linking to the thread's project. Hidden
 * while the project lookup is pending or when it fails (e.g. the project
 * was deleted) — an unresolvable affiliation degrades silently.
 */
function ProjectAffiliationBadge({ projectId }: { projectId: string }) {
  const { data: project } = useProject(projectId);
  if (!project) {
    return null;
  }
  return (
    <Link
      href={`/workspace/projects/${encodeURIComponent(project.id)}`}
      className="text-muted-foreground hover:text-foreground inline-flex max-w-40 shrink-0 items-center gap-1 truncate rounded-full border px-2 py-0.5 text-xs font-normal transition-colors"
    >
      <Folder className="size-3 shrink-0" />
      <span className="truncate">{project.name}</span>
    </Link>
  );
}
