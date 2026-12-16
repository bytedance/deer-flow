"use client";

import { BotIcon, PlusSquare } from "lucide-react";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import type { PromptInputMessage } from "@/components/ai-elements/prompt-input";
import { Button } from "@/components/ui/button";
import { AgentWelcome } from "@/components/workspace/agent-welcome";
import { ArtifactTrigger } from "@/components/workspace/artifacts";
import { BrowserTrigger } from "@/components/workspace/browser-view";
import {
  ChatBox,
  useMarkOpenThreadRead,
  useThreadChat,
} from "@/components/workspace/chats";
import { ContextUsageBadge } from "@/components/workspace/context-usage-badge";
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
import { ThreadSubagentBatches } from "@/components/workspace/thread-subagent-batches";
import { ThreadTitle } from "@/components/workspace/thread-title";
import { TodoList } from "@/components/workspace/todo-list";
import { TokenUsageIndicator } from "@/components/workspace/token-usage-indicator";
import { Tooltip } from "@/components/workspace/tooltip";
import { useActiveGoal } from "@/components/workspace/use-active-goal";
import { WorkspaceSidebarTrigger } from "@/components/workspace/workspace-sidebar-trigger";
import { useAgent } from "@/core/agents";
import { useAuth } from "@/core/auth/AuthProvider";
import { hasPermission, PERMISSIONS } from "@/core/auth/permissions";
import { type WorkerReferencePayload } from "@/core/coordination/references";
import {
  useBrowserControlEnabled,
  useKnowledgeBaseEnabled,
} from "@/core/features";
import { useI18n } from "@/core/i18n/hooks";
import {
  knowledgeScopeToSelection,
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
import { useThreadScheduledTaskEvents } from "@/core/scheduled-tasks/events";
import { useLocalSettings, useThreadSettings } from "@/core/settings";
import { resolveThreadContext, selectThreadModel } from "@/core/settings/store";
import { createThread } from "@/core/threads/api";
import {
  useThreadMetadata,
  useThreadStream,
  useThreadTokenUsage,
} from "@/core/threads/hooks";
import {
  selectContextUsage,
  selectContextUsageBreakdown,
  threadTokenUsageToTokenUsage,
} from "@/core/threads/token-usage";
import { projectIdOfThread, textOfMessage } from "@/core/threads/utils";
import { env } from "@/env";
import { cn } from "@/lib/utils";

export default function AgentChatPage() {
  const { t, locale } = useI18n();
  const { user } = useAuth();
  const canStopStreaming = hasPermission(user, PERMISSIONS.RUNS_CANCEL);
  const canCreateRuns = hasPermission(user, PERMISSIONS.RUNS_CREATE);
  const router = useRouter();

  const { agent_name } = useParams<{
    agent_name: string;
  }>();

  const { agent, isLoading: agentSkillsLoading } = useAgent(agent_name);

  const { threadId, setThreadId, isNewThread, setIsNewThread, isMock } =
    useThreadChat();
  // `isNewThread` gates history/token-usage fetches until the backend creates
  // the thread. `isWelcomeMode` controls only the centered welcome layout, so
  // it can flip immediately on submit without triggering eager history loads.
  const [isWelcomeMode, setIsWelcomeMode] = useState(isNewThread);
  const [settings, setSettings] = useThreadSettings(threadId);
  const modelControl = useModelControl(
    `${user?.id ?? "anonymous"}:${agent_name}:${threadId}`,
    locale,
  );
  const prepareModelControl = modelControl.prepare;
  const [localSettings, setLocalSettings] = useLocalSettings();
  const { enabled: browserControlEnabled } = useBrowserControlEnabled();
  const { scopeSelectionEnabled } = useKnowledgeBaseEnabled();
  const { tokenUsageEnabled } = useModels();
  const threadTokenUsage = useThreadTokenUsage(
    isNewThread || isMock ? undefined : threadId,
    { enabled: !isMock },
  );
  const threadMetadata = useThreadMetadata(threadId, {
    enabled: !isNewThread && !isMock,
    isMock,
  });
  // A saved thread that exists on the server is being read while open:
  // clears its unread dot (sidebar and chats list) on every device.
  const markThreadRead = useMarkOpenThreadRead(threadId, {
    enabled: !isNewThread && !isMock && threadMetadata.data != null,
  });
  // Lifecycle lines of schedules created in this chat ("Paused by agent",
  // "Finished"); they stay after the task is deleted.
  const scheduledTaskEvents = useThreadScheduledTaskEvents(threadId, {
    isNewThread,
    enabled: !isMock,
  });
  const backendTokenUsage = threadTokenUsageToTokenUsage(threadTokenUsage.data);
  const contextUsage = selectContextUsage(threadTokenUsage.data);
  const contextUsageBreakdown = selectContextUsageBreakdown(
    threadTokenUsage.data,
  );

  const { showNotification } = useNotification();
  const selectorVisible =
    scopeSelectionEnabled && env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY !== "true";
  const agentKnowledgeEnabled =
    agent !== null &&
    (agent.tool_groups == null || agent.tool_groups.includes("knowledge"));
  const [knowledgeScopeOverride, setKnowledgeScope] =
    useState<KnowledgeScopeSelection | null>(null);
  const previousConversationRef = useRef({
    agentName: agent_name,
    threadId,
    isNewThread,
  });

  const knowledgeScope = useMemo(
    () =>
      knowledgeScopeOverride ??
      knowledgeScopeToSelection(agent?.knowledge_scope),
    [knowledgeScopeOverride, agent?.knowledge_scope],
  );

  useEffect(() => {
    const previous = previousConversationRef.current;
    if (previous.agentName !== agent_name || previous.threadId !== threadId) {
      const isNewThreadRouteReplacement =
        previous.agentName === agent_name &&
        previous.isNewThread &&
        !isNewThread;
      if (!isNewThreadRouteReplacement) {
        setKnowledgeScope(null);
      }
    }
    previousConversationRef.current = {
      agentName: agent_name,
      threadId,
      isNewThread,
    };
  }, [agent_name, isNewThread, selectorVisible, threadId]);

  const currentKnowledgeScopeSnapshot = useMemo(
    () =>
      selectorVisible && agentKnowledgeEnabled && knowledgeScope
        ? buildKnowledgeScopeSnapshot(knowledgeScope)
        : null,
    [agentKnowledgeEnabled, knowledgeScope, selectorVisible],
  );

  useEffect(() => {
    setIsWelcomeMode(isNewThread);
  }, [isNewThread]);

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
    hasMoreHistory,
    loadMoreHistory,
    approvalRequests,
    hasPendingApproval,
    submitHitlApproval,
    waitingForInputRunIds,
  } = useThreadStream({
    threadId: isNewThread ? undefined : threadId,
    displayThreadId: threadId,
    assistantId: agent_name,
    context: { ...settings.context, agent_name: agent_name },
    isMock,
    onSend: () => {
      setIsWelcomeMode(false);
    },
    onStart: (createdThreadId) => {
      // ! Important: Never use next.js router for navigation in this case, otherwise it will cause the thread to re-mount and lose all states. Use native history API instead.
      history.replaceState(
        null,
        "",
        `/workspace/agents/${agent_name}/chats/${createdThreadId}`,
      );
      setThreadId(createdThreadId);
      setIsNewThread(false);
    },
    onFinish: (state) => {
      // A run in this thread ended (a send, or a joined scheduled run) while
      // it is open: it has been read.
      markThreadRead();
      if (document.hidden || !document.hasFocus()) {
        const lastMessage = state.messages[state.messages.length - 1];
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
  });

  useMarkOpenSidebarResult(
    isNewThread || isMock ? null : threadId,
    threadMetadata.data,
    !isHistoryLoading && !thread.isLoading,
    thread.messages,
    scheduledTaskEvents.data,
  );

  const hasThreadMessages = thread.messages.length > 0;

  useEffect(() => {
    if (
      !isNewThread &&
      !isMock &&
      threadMetadata.data === null &&
      !threadMetadata.isLoading &&
      !threadMetadata.isFetching &&
      !isHistoryLoading &&
      !hasMoreHistory &&
      !hasThreadMessages
    ) {
      router.replace(`/workspace/agents/${agent_name}/chats/new`);
    }
  }, [
    agent_name,
    hasMoreHistory,
    hasThreadMessages,
    isHistoryLoading,
    isMock,
    isNewThread,
    router,
    threadMetadata.data,
    threadMetadata.isFetching,
    threadMetadata.isLoading,
  ]);

  const submissionEpochRef = useRef(0);
  useEffect(
    () => () => {
      submissionEpochRef.current += 1;
    },
    [agent_name, threadId, user?.id],
  );

  const handleSubmit = useCallback(
    async (message: PromptInputMessage, options?: InputBoxSubmitOptions) => {
      const submissionEpoch = submissionEpochRef.current;
      const choice = await prepareModelControl(message.text);
      if (submissionEpochRef.current !== submissionEpoch)
        throw new Error("thread-submission-stale");
      const modelInput = modelTaskInput(message.text, choice);
      const runContext: Record<string, unknown> = { agent_name };
      if (
        choice?.scope === "conversation" &&
        !modelInput.text &&
        message.files.length === 0 &&
        isNewThread
      ) {
        await createThread(threadId);
        if (submissionEpochRef.current !== submissionEpoch)
          throw new Error("thread-submission-stale");
      }
      if (choice?.model_name) {
        if (choice.scope === "task") {
          if (settings.context.mode !== "ultra") {
            toast.error(
              locale.startsWith("zh")
                ? "当前未启用子任务，请先启用 Ultra 模式。"
                : "Subtasks are disabled. Enable Ultra mode first.",
            );
            throw new Error("subtasks-disabled");
          }
          runContext.subagent_model_name = choice.model_name;
        } else {
          runContext.model_name = choice.model_name;
          runContext.model_selection_requested = choice.model_name;
        }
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
      }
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
          history.replaceState(
            null,
            "",
            `/workspace/agents/${agent_name}/chats/${threadId}`,
          );
          setThreadId(threadId);
          setIsNewThread(false);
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
        onSent: () => {
          const url = new URL(window.location.href);
          url.searchParams.delete("message");
          url.searchParams.delete("message_seq");
          history.replaceState(
            null,
            "",
            `${url.pathname}${url.search}${url.hash}`,
          );
          scopedOptions?.onSent?.();
        },
        additionalKwargs: {
          ...scopedOptions?.additionalKwargs,
          ...modelInput.additionalKwargs,
        },
      };
      const sendPromise = sendMessage(
        threadId,
        { ...message, text: modelInput.text },
        runContext,
        executionOptions,
      );
      try {
        await sendPromise;
      } catch (error) {
        // A first send whose run request was rejected never became a turn
        // (upstream #8039): put the welcome layout back. The hook keeps the
        // composer's text and draft. A session that Gateway admission may have
        // created for that rejected send is left alone; removing it needs a
        // server-side conditional delete.
        if (submissionEpochRef.current === submissionEpoch && isNewThread) {
          setIsWelcomeMode(true);
        }
        throw error;
      }
    },
    [
      currentKnowledgeScopeSnapshot,
      sendMessage,
      threadId,
      agent_name,
      prepareModelControl,
      settings.context.mode,
      locale,
      isNewThread,
      setThreadId,
      setIsNewThread,
    ],
  );

  const handleSubmitHumanInput = useCallback(
    async (request: HumanInputRequest, response: HumanInputResponse) => {
      let sent = false;
      await sendMessage(
        threadId,
        {
          text: buildHumanInputResponseText(request, response),
          files: [],
        },
        { agent_name },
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
    },
    [agent_name, currentKnowledgeScopeSnapshot, sendMessage, threadId],
  );
  const handleSubmitApproval = useCallback(
    (
      request: (typeof approvalRequests)[number],
      responses: Parameters<typeof submitHitlApproval>[2],
    ) => submitHitlApproval(threadId, request, responses),
    [submitHitlApproval, threadId],
  );

  const handleStop = useCallback(async () => {
    await thread.stop();
  }, [thread]);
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

  const tokenUsageInlineMode = tokenUsageEnabled
    ? localSettings.tokenUsage.inlineMode
    : "off";
  const hasTodos = (thread.values.todos?.length ?? 0) > 0;
  const agentBrowserEnabled =
    agent !== null &&
    (agent.tool_groups == null || agent.tool_groups.includes("browser"));
  const browserEnabled =
    !isNewThread && !isMock && browserControlEnabled && agentBrowserEnabled;
  const { activeGoal, hasGoal, goalOutcome, setLocalGoal } = useActiveGoal(
    threadId,
    thread.values.goal,
    thread.values.goal_outcome,
    thread.messages,
  );
  const hasOpenHumanInputCard = useMemo(
    () =>
      hasOpenHumanInputRequest(
        thread.messages,
        (message) => !isHiddenFromUIMessage(message),
      ),
    [thread.messages],
  );
  // A goal blocks edit-and-rerun server-side; show the pencil locked.
  const editBase =
    !isNewThread &&
    !isMock &&
    env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY !== "true" &&
    !isUploading &&
    !thread.isLoading &&
    !hasOpenHumanInputCard &&
    !hasPendingApproval;

  return (
    <ThreadContext.Provider value={{ thread, isMock }}>
      <SidecarProvider
        parentThreadId={threadId}
        context={{ ...settings.context, agent_name }}
        isMock={isMock}
      >
        <ChatBox threadId={threadId} browserEnabled={browserEnabled}>
          <div className="relative flex size-full min-h-0 justify-between">
            <header
              className={cn(
                "absolute top-0 right-0 left-0 flex h-12 shrink-0 items-center gap-2 px-2 sm:px-4",
                isWelcomeMode
                  ? "bg-background/0 z-40 backdrop-blur-none"
                  : "bg-background/80 z-30 shadow-xs backdrop-blur",
              )}
            >
              <WorkspaceSidebarTrigger className="md:hidden" />
              {/* Agent badge */}
              <div className="flex min-w-0 shrink-0 items-center gap-1.5 rounded-md border px-2 py-1">
                <BotIcon className="text-primary h-3.5 w-3.5" />
                <span className="hidden max-w-24 truncate text-xs font-medium sm:inline sm:max-w-none">
                  {agent?.display_name?.length
                    ? agent.display_name
                    : (agent?.name ?? agent_name)}
                </span>
              </div>

              <div className="flex min-w-0 flex-1 items-center text-sm font-medium">
                <ThreadTitle
                  threadId={threadId}
                  thread={thread}
                  canonicalTitle={threadMetadata.data?.values?.title}
                />
                {!isNewThread &&
                  !isMock &&
                  env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY !== "true" && (
                    <ThreadArchiveStatus
                      threadId={threadId}
                      metadata={threadMetadata.data?.metadata}
                    />
                  )}
              </div>
              <div className="flex shrink-0 items-center sm:mr-4">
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
                <Tooltip content={t.agents.newChat}>
                  <Button
                    className="px-2 sm:px-3"
                    size="sm"
                    variant="secondary"
                    onClick={() => {
                      router.push(`/workspace/agents/${agent_name}/chats/new`);
                    }}
                  >
                    <PlusSquare />
                    <span className="hidden sm:inline">{t.agents.newChat}</span>
                  </Button>
                </Tooltip>
                {tokenUsageEnabled ? (
                  <TokenUsageIndicator
                    threadId={isNewThread ? undefined : threadId}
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
                <SidecarTrigger />
                {browserEnabled && <BrowserTrigger />}
                <ExportTrigger threadId={threadId} />
                <ThreadExtensionActions threadId={threadId} />
                <ArtifactTrigger />
              </div>
            </header>

            <main className="flex min-h-0 max-w-full grow flex-col">
              <div className="flex min-h-0 flex-1 justify-center">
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
                  paddingBottom={MESSAGE_LIST_DEFAULT_PADDING_BOTTOM}
                  hasMoreHistory={hasMoreHistory}
                  loadMoreHistory={loadMoreHistory}
                  isHistoryLoading={isHistoryLoading}
                  tokenUsageInlineMode={tokenUsageInlineMode}
                  approvalRequests={approvalRequests}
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
                  onSubmitApproval={handleSubmitApproval}
                  canRegenerate={
                    !isNewThread &&
                    !isMock &&
                    env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY !== "true" &&
                    !isUploading &&
                    !thread.isLoading &&
                    !hasPendingApproval
                  }
                  onRegenerateMessage={handleRegenerate}
                  canEdit={editBase && !hasGoal}
                  editLockedByGoal={editBase && hasGoal}
                  onEditAndRegenerateMessage={handleEditAndRegenerate}
                  onSubmitHumanInput={
                    isMock || env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY === "true"
                      ? undefined
                      : handleSubmitHumanInput
                  }
                />
              </div>

              <div
                className={cn(
                  "right-0 bottom-0 left-0 z-30 flex justify-center px-3 sm:px-4",
                  isWelcomeMode ? "absolute" : "relative shrink-0 pb-4",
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

                  {modelControl.request && (
                    <div className="mb-3" data-testid="model-selection-card">
                      <HumanInputCard
                        request={modelControl.request}
                        onSubmit={(response) => modelControl.choose(response)}
                      />
                    </div>
                  )}
                  <ThreadRunInputs
                    inputs={runInputs}
                    threadId={isNewThread || isMock ? undefined : threadId}
                    isRunning={thread.isLoading}
                    canCreate={canCreateRuns}
                    canCancel={canStopStreaming}
                  />
                  <InputBox
                    className={cn(
                      "bg-background/5 w-full",
                      isWelcomeMode && "-translate-y-2 sm:-translate-y-4",
                    )}
                    isWelcomeMode={isWelcomeMode}
                    threadId={threadId}
                    projectId={
                      !isNewThread && threadMetadata.data
                        ? projectIdOfThread(threadMetadata.data)
                        : null
                    }
                    draftThreadId={isNewThread ? "new" : threadId}
                    draftAgentName={agent_name}
                    agentSkillNames={agent?.skills}
                    agentSkillsLoading={agentSkillsLoading}
                    defaultModelName={agent?.model}
                    agentReasoning={agent}
                    knowledgeScopeControl={
                      selectorVisible && knowledgeScope ? (
                        <KnowledgeScopeSelector
                          agentName={agent_name}
                          disabled={
                            thread.isLoading ||
                            isUploading ||
                            hasPendingApproval
                          }
                          selection={knowledgeScope}
                          unavailableReason={
                            agentKnowledgeEnabled
                              ? undefined
                              : t.knowledge.scope.agentUnavailable
                          }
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
                        <AgentWelcome agent={agent} agentName={agent_name} />
                      )
                    }
                    disabled={
                      env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY === "true" ||
                      isUploading ||
                      modelControl.busy ||
                      (selectorVisible && agent === null) ||
                      (!isNewThread && isHistoryLoading) ||
                      hasPendingApproval
                    }
                    inputLocked={hasPendingApproval}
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
                    onSubmit={handleSubmit}
                    onBusySubmit={canSendInput ? sendInput : undefined}
                    onStop={handleStop}
                    canStopStreaming={canStopStreaming}
                    canCreateRuns={canCreateRuns}
                  />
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
}
