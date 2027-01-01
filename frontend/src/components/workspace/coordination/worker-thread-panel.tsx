"use client";

import { useQueryClient } from "@tanstack/react-query";
import {
  AtSign,
  Bot,
  ChevronDown,
  File,
  Maximize2,
  Square,
  X,
} from "lucide-react";
import Link from "next/link";
import { useEffect, useRef, useState, type RefObject } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useAuth } from "@/core/auth/AuthProvider";
import { hasPermission, PERMISSIONS } from "@/core/auth/permissions";
import {
  authorizeCoordinationTask,
  cancelCoordinationTask,
  COORDINATION_TASKS_QUERY_KEY,
  coordinationArtifactUrl,
  invalidateWorkerThreadQueries,
  resumeCoordinationTask,
  submitCoordinationInput,
  useCoordinationTask,
  workerApprovalState,
  workerPauseKey,
  workerReplyState,
  type TaskSummary,
  workerDisplayTitle,
} from "@/core/coordination";
import { useI18n } from "@/core/i18n/hooks";
import {
  buildHumanInputResponseText,
  type HitlApprovalRequest,
  type HitlApprovalResponse,
  type HumanInputRequest,
  type HumanInputResponse,
} from "@/core/messages/human-input";
import { useThreadSettings } from "@/core/settings";
import { useThreadMetadata, useThreadStream } from "@/core/threads/hooks";
import { pathOfThread } from "@/core/threads/utils";
import { uuid } from "@/core/utils/uuid";

import { ArtifactsProvider } from "../artifacts/context";
import { MessageList } from "../messages";
import { ThreadContext } from "../messages/context";

import { useWorkerPanel } from "./context";
import {
  useWorkerStatusLabel,
  workerStatus,
  WorkerStatusDot,
} from "./session-relations-card";
import { WorkerAuthorizationAlert } from "./worker-authorization-alert";
import { useWorkerDrafts, WorkerComposer } from "./worker-composer";

type WorkerInputRetries = Map<string, { payload: string; requestId: string }>;

export function WorkerThreadPanel() {
  const { selectedTaskId, tasks, close } = useWorkerPanel();
  const { t } = useI18n();
  const [streamingTaskId, setStreamingTaskId] = useState<string | null>(null);
  const draftState = useWorkerDrafts();
  const retries = useRef<WorkerInputRetries>(new Map());
  const retrieval = useCoordinationTask(
    selectedTaskId,
    selectedTaskId !== null && selectedTaskId === streamingTaskId,
  );
  const item =
    retrieval.data ?? tasks.find(({ task }) => task.id === selectedTaskId);
  if (!item) {
    return (
      <div className="flex h-full flex-col">
        <header className="border-border/70 flex h-12 shrink-0 items-center gap-1 border-b px-3">
          <span className="flex-1 text-sm">
            {t.coordinationTasks.relations}
          </span>
          <Button
            variant="ghost"
            size="icon-sm"
            aria-label={t.common.close}
            onClick={close}
          >
            <X />
          </Button>
        </header>
        <div className="text-muted-foreground grid flex-1 place-content-center gap-2 text-sm">
          {retrieval.isError ? (
            <>
              <p>{t.coordinationTasks.loadFailed}</p>
              <Button
                variant="outline"
                size="sm"
                onClick={() => void retrieval.refetch()}
              >
                {t.coordinationTasks.retry}
              </Button>
            </>
          ) : (
            <p role="status">{t.common.loading}</p>
          )}
        </div>
      </div>
    );
  }
  return (
    <WorkerConversation
      key={item.task.id}
      item={item}
      draftState={draftState}
      retries={retries}
      onStreamingTaskChange={setStreamingTaskId}
    />
  );
}

function WorkerConversation({
  item,
  draftState,
  retries,
  onStreamingTaskChange,
}: {
  item: TaskSummary;
  draftState: ReturnType<typeof useWorkerDrafts>;
  retries: RefObject<WorkerInputRetries>;
  onStreamingTaskChange: (taskId: string | null) => void;
}) {
  const { t } = useI18n();
  const { tasks, openTask, close, canReference, referenceTask } =
    useWorkerPanel();
  const { user, refreshUser } = useAuth();
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [composerOpen, setComposerOpen] = useState(false);
  const actionInFlight = useRef(false);
  const { task, assignment, execution } = item;
  const threadId = assignment?.thread_id;
  const runId = execution?.run_id;
  const executionStatus = execution?.status;
  const previousExecution = useRef({ threadId, runId, executionStatus });
  const belongsToCurrentThread = tasks.some(
    (entry) => entry.task.id === task.id,
  );
  const [settings] = useThreadSettings(threadId ?? task.id);
  const metadata = useThreadMetadata(threadId);
  const stream = useThreadStream({
    threadId,
    assistantId: assignment?.assistant_id,
    context: settings.context,
    hiddenFromThreadLists: true,
    onPermissionDenied: () => {
      void refreshUser();
    },
    restInterrupts: metadata.data?.interrupts,
    restInterruptsLoading: metadata.isLoading,
    restInterruptsError: metadata.isError,
    restInterruptsUpdatedAt: metadata.dataUpdatedAt,
  });
  useEffect(() => {
    onStreamingTaskChange(stream.isStreamActive ? task.id : null);
    return () => onStreamingTaskChange(null);
  }, [onStreamingTaskChange, stream.isStreamActive, task.id]);
  useEffect(() => {
    const previous = previousExecution.current;
    previousExecution.current = { threadId, runId, executionStatus };
    if (
      threadId &&
      (previous.threadId !== threadId ||
        previous.runId !== runId ||
        previous.executionStatus !== executionStatus)
    ) {
      invalidateWorkerThreadQueries(queryClient, threadId);
    }
  }, [executionStatus, queryClient, runId, threadId]);
  const { approvalRequests, approvalExecutionId } = workerApprovalState(
    execution,
    stream.approvalRequests,
  );
  const needsApproval =
    stream.hasPendingApproval ||
    execution?.pending_input?.kind === "hitl_approval";
  const pendingInput = execution?.pending_input;
  const settled = task.status === "succeeded" || task.status === "failed";
  const status = workerStatus(item);
  const statusLabel = useWorkerStatusLabel(status);
  const authorizationRequired = item.authorization_required;
  const canCreateRuns = hasPermission(user, PERMISSIONS.RUNS_CREATE);
  const editable =
    canCreateRuns &&
    !authorizationRequired &&
    !["cancelling", "cancelled"].includes(task.status);
  const canReply = editable && !needsApproval;
  const { activeRequestId, needsReply: showReplyComposer } = workerReplyState(
    canReply ? item : undefined,
    stream.thread.messages,
  );
  const canContinue = canReply && !item.waiting_for_input;
  const showComposer = (canContinue && composerOpen) || showReplyComposer;
  const followUpKey = JSON.stringify([task.id]);
  const pauseKey = workerPauseKey(task.id, execution);
  const canCancel =
    hasPermission(user, PERMISSIONS.RUNS_CANCEL) &&
    ["queued", "running"].includes(task.status);
  const title = task.title ?? task.objective;

  async function runAction(
    action: () => Promise<unknown>,
    { waitForRefresh = false } = {},
  ) {
    if (actionInFlight.current) throw new Error("A worker action is pending");
    actionInFlight.current = true;
    setBusy(true);
    try {
      await action();
    } catch (error) {
      toast.error(t.coordinationTasks.actionFailed);
      throw error;
    } finally {
      const refresh = queryClient.invalidateQueries({
        queryKey: COORDINATION_TASKS_QUERY_KEY,
      });
      if (threadId) invalidateWorkerThreadQueries(queryClient, threadId);
      if (waitForRefresh) await refresh;
      actionInFlight.current = false;
      setBusy(false);
    }
  }

  async function send(
    input:
      | { content: string }
      | {
          value: string | { responses: HitlApprovalResponse[] };
          expectedInterruptId?: string;
        },
  ) {
    await runAction(async () => {
      const retryKey = "value" in input ? pauseKey : followUpKey;
      const payload = JSON.stringify(input);
      const previous = retries.current.get(retryKey);
      const attempt =
        previous?.payload === payload
          ? previous
          : { payload, requestId: uuid() };
      retries.current.set(retryKey, attempt);
      const { requestId } = attempt;
      if ("value" in input) {
        if (!execution?.id) throw new Error("Worker pause is unavailable");
        await resumeCoordinationTask(task.id, {
          ...input,
          requestId,
          expectedExecutionId: execution.id,
        });
      } else {
        await submitCoordinationInput(task.id, {
          requestId,
          content: input.content,
        });
      }
      if (retries.current.get(retryKey) === attempt)
        retries.current.delete(retryKey);
    });
  }

  async function submitHumanInput(
    request: HumanInputRequest,
    response: HumanInputResponse,
  ) {
    if (!activeRequestId || request.request_id !== activeRequestId)
      return false;
    try {
      await send({
        value: buildHumanInputResponseText(request, response),
        expectedInterruptId: request.request_id,
      });
      return true;
    } catch {
      return false;
    }
  }

  async function submitApproval(
    request: HitlApprovalRequest,
    responses: HitlApprovalResponse[],
  ) {
    if (request.transport === "live" && threadId)
      return stream.submitHitlApproval(threadId, request, responses);
    try {
      await send({
        value: { responses },
        expectedInterruptId:
          request.actions[0]?.request_id ??
          execution?.pending_input?.interrupt_id ??
          undefined,
      });
      return true;
    } catch {
      return false;
    }
  }

  return (
    <section
      className="bg-background flex size-full min-w-0 flex-col"
      aria-label={title}
    >
      <header className="border-border/70 flex h-12 shrink-0 items-center gap-1 border-b px-3">
        <div className="min-w-0 flex-1">
          {tasks.length > 1 ? (
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  variant="outline"
                  size="sm"
                  className="max-w-full rounded-full px-2"
                  aria-label={t.coordinationTasks.switchWorker}
                >
                  <Bot />
                  <span className="truncate">{title}</span>
                  <ChevronDown className="size-3" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent
                align="start"
                className="max-h-72 max-w-72 overflow-auto"
              >
                {tasks.map((candidate) => (
                  <DropdownMenuItem
                    key={candidate.task.id}
                    onSelect={() => openTask(candidate.task.id)}
                  >
                    <WorkerStatusDot status={workerStatus(candidate)} />
                    <span className="truncate">
                      {candidate.task.title ?? candidate.task.objective}
                    </span>
                  </DropdownMenuItem>
                ))}
              </DropdownMenuContent>
            </DropdownMenu>
          ) : (
            <span
              title={title}
              className="bg-muted inline-flex max-w-full items-center gap-1.5 rounded-full px-2 py-1 text-xs font-medium"
            >
              <Bot className="size-4 shrink-0" />
              <span className="truncate">{title}</span>
            </span>
          )}
        </div>
        <span className="text-muted-foreground flex shrink-0 items-center gap-1.5 px-1 text-xs">
          <WorkerStatusDot status={status} />
          {statusLabel}
        </span>
        {canReference && belongsToCurrentThread && (
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            title={t.coordinationTasks.referenceInChat}
            aria-label={t.coordinationTasks.referenceInChat}
            onClick={() =>
              referenceTask(task.id, {
                title: workerDisplayTitle(item, t.pages.untitled),
                workerThreadId: assignment?.thread_id,
              })
            }
          >
            <AtSign className="size-4" />
          </Button>
        )}
        {canCancel && (
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            title={t.coordinationTasks.cancel}
            aria-label={t.coordinationTasks.cancel}
            disabled={busy}
            onClick={() =>
              void runAction(() =>
                cancelCoordinationTask(task.id, task.revision),
              ).catch(() => undefined)
            }
          >
            <Square className="size-3.5" />
          </Button>
        )}
        {threadId && (
          <Button variant="ghost" size="icon-sm" asChild>
            <Link
              href={pathOfThread(threadId)}
              title={t.coordinationTasks.expand}
              aria-label={t.coordinationTasks.expand}
            >
              <Maximize2 />
            </Link>
          </Button>
        )}
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          title={t.common.close}
          aria-label={t.common.close}
          onClick={close}
        >
          <X />
        </Button>
      </header>

      {authorizationRequired && (
        <div className="border-b px-3 py-2">
          <WorkerAuthorizationAlert
            canRenew={canCreateRuns}
            busy={busy}
            onRenew={() =>
              void runAction(() => authorizeCoordinationTask(task.id), {
                waitForRefresh: true,
              }).catch(() => undefined)
            }
          />
        </div>
      )}
      {execution?.error && (
        <p
          role="alert"
          className="text-destructive border-b px-3 py-2 text-sm break-words"
        >
          {execution.error}
        </p>
      )}
      <div className="min-h-0 flex-1">
        {threadId && (
          <ArtifactsProvider isolatedPath={pathOfThread(threadId)}>
            <ThreadContext.Provider
              value={{ thread: stream.thread, isMock: false }}
            >
              <MessageList
                threadId={threadId}
                thread={stream.thread}
                className="size-full"
                paddingBottom={24}
                sidecarSurface
                initialScroll="instant"
                resizeScroll="instant"
                activeRunId={stream.activeRunId}
                activeRunStartedAt={stream.activeRunStartedAt}
                hasMoreHistory={stream.hasMoreHistory}
                loadMoreHistory={stream.loadMoreHistory}
                isHistoryLoading={stream.isHistoryLoading}
                approvalRequests={approvalRequests}
                approvalExecutionId={approvalExecutionId}
                approvalMetadataLoading={
                  stream.hasPendingApproval &&
                  approvalRequests.length === 0 &&
                  metadata.isLoading
                }
                approvalMetadataError={
                  stream.hasPendingApproval &&
                  approvalRequests.length === 0 &&
                  metadata.isError
                }
                onReloadApprovalMetadata={() => metadata.refetch()}
                waitingForInputRunIds={stream.waitingForInputRunIds}
                activeHumanInputRequestId={activeRequestId}
                onSubmitHumanInput={
                  !busy && activeRequestId ? submitHumanInput : undefined
                }
                onSubmitApproval={
                  editable && !busy ? submitApproval : undefined
                }
              />
            </ThreadContext.Provider>
          </ArtifactsProvider>
        )}
      </div>

      {!!execution?.artifacts?.length && (
        <details
          open
          className="text-muted-foreground max-h-32 shrink-0 overflow-y-auto border-t px-3 py-2 text-xs"
        >
          <summary className="cursor-pointer">
            {t.coordinationTasks.artifacts}
          </summary>
          <div className="mt-2 flex flex-wrap gap-1.5">
            {execution.artifacts.map((artifact) => (
              <a
                key={artifact.id}
                href={coordinationArtifactUrl(task.id, artifact.id)}
                title={artifact.source_path}
                className="hover:bg-muted flex max-w-full items-center gap-1 rounded-lg border px-2 py-1"
              >
                <File className="size-3 shrink-0" />
                <span className="truncate">
                  {artifact.source_path.split("/").at(-1)}
                </span>
              </a>
            ))}
          </div>
        </details>
      )}

      {showComposer ? (
        <WorkerComposer
          className="shrink-0 px-3 pt-2 pb-3"
          item={item}
          draftState={draftState}
          busy={busy}
          onCancel={() => setComposerOpen(false)}
          onSubmit={async (message) => {
            if (showReplyComposer) {
              await send({
                value: message,
                expectedInterruptId:
                  pendingInput?.interrupt_id ??
                  pendingInput?.request?.request_id,
              });
            } else {
              await send({ content: message });
              if (settled) setComposerOpen(false);
            }
          }}
        />
      ) : canContinue ? (
        <div className="flex shrink-0 justify-end px-3 pt-2 pb-3">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={busy}
            onClick={() => setComposerOpen(true)}
          >
            {t.coordinationTasks.continueWorker}
          </Button>
        </div>
      ) : (
        needsApproval &&
        !stream.approvalRequests.length && (
          <p className="text-muted-foreground shrink-0 px-3 pt-2 pb-3 text-xs">
            {t.coordinationTasks.needsApproval}
          </p>
        )
      )}
    </section>
  );
}
