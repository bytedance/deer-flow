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
import {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type Dispatch,
  type RefObject,
  type SetStateAction,
} from "react";
import { toast } from "sonner";

import {
  PromptInput,
  PromptInputBody,
  PromptInputFooter,
  PromptInputProvider,
  PromptInputSubmit,
  PromptInputTextarea,
  usePromptInputController,
} from "@/components/ai-elements/prompt-input";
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
  formatWorkerInterruptPrompt,
  invalidateWorkerThreadQueries,
  resumeCoordinationTask,
  submitCoordinationInput,
  useCoordinationTask,
  workerPauseKey,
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
import { textOnlyPromptEvents } from "../text-only-prompt-events";

import { useWorkerPanel } from "./context";
import {
  useWorkerStatusLabel,
  workerStatus,
  WorkerStatusDot,
} from "./session-relations-card";
import { WorkerAuthorizationAlert } from "./worker-authorization-alert";

type WorkerDrafts = Map<string, string>;
type WorkerInputRetries = Map<string, { payload: string; requestId: string }>;

function SyncWorkerDraft({ draft }: { draft: string }) {
  const {
    textInput: { setInput },
  } = usePromptInputController();
  useLayoutEffect(() => {
    // A reply can settle after its keyed provider has remounted.
    setInput(draft);
  }, [draft, setInput]);
  return null;
}

export function WorkerThreadPanel() {
  const { selectedTaskId, tasks, close } = useWorkerPanel();
  const { t } = useI18n();
  const [streamingTaskId, setStreamingTaskId] = useState<string | null>(null);
  const [drafts, setDrafts] = useState<WorkerDrafts>(() => new Map());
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
      drafts={drafts}
      setDrafts={setDrafts}
      retries={retries}
      onStreamingTaskChange={setStreamingTaskId}
    />
  );
}

function WorkerConversation({
  item,
  drafts,
  setDrafts,
  retries,
  onStreamingTaskChange,
}: {
  item: TaskSummary;
  drafts: WorkerDrafts;
  setDrafts: Dispatch<SetStateAction<WorkerDrafts>>;
  retries: RefObject<WorkerInputRetries>;
  onStreamingTaskChange: (taskId: string | null) => void;
}) {
  const { t } = useI18n();
  const { tasks, openTask, close, canReference, referenceTask } =
    useWorkerPanel();
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [composerOpen, setComposerOpen] = useState(false);
  const reopenHintId = useId();
  const actionInFlight = useRef(false);
  const replyPromptId = useId();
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
    restInterrupts: metadata.data?.interrupts,
    restInterruptsLoading: metadata.isLoading,
    restInterruptsError: metadata.isError,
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
  const needsApproval =
    stream.hasPendingApproval ||
    execution?.pending_input?.kind === "hitl_approval";
  const pendingInput = execution?.pending_input;
  const replyRequired =
    item.waiting_for_input &&
    (execution?.pause_kind === "clarification" ||
      pendingInput?.kind === "interrupt");
  const settled = task.status === "succeeded" || task.status === "failed";
  const status = workerStatus(item);
  const statusLabel = useWorkerStatusLabel(status);
  const authorizationRequired = item.authorization_required;
  const canCreateRuns = hasPermission(user, PERMISSIONS.RUNS_CREATE);
  const editable =
    canCreateRuns &&
    !authorizationRequired &&
    !["cancelling", "cancelled"].includes(task.status);
  const canContinue = editable && !needsApproval && !item.waiting_for_input;
  const showReplyComposer = editable && !needsApproval && replyRequired;
  const showComposer = (canContinue && composerOpen) || showReplyComposer;
  const followUpKey = JSON.stringify([task.id]);
  const pauseKey = workerPauseKey(task.id, execution);
  const draftKey = showReplyComposer ? pauseKey : followUpKey;
  const draft = drafts.get(draftKey) ?? "";
  const replyPrompt = showReplyComposer
    ? formatWorkerInterruptPrompt(pendingInput)
    : undefined;
  const inputLabel = showReplyComposer
    ? t.coordinationTasks.replyToWorker
    : t.coordinationTasks.followUp;
  const showReopenHint = settled && !showReplyComposer;
  const canCancel =
    hasPermission(user, PERMISSIONS.RUNS_CANCEL) &&
    ["queued", "running"].includes(task.status);
  const title = task.title ?? task.objective;

  function updateDraft(value: string, submittedText?: string) {
    setDrafts((current) => {
      const previous = current.get(draftKey) ?? "";
      if (
        value === previous ||
        (submittedText !== undefined && submittedText !== previous)
      ) {
        return current;
      }
      const updated = new Map(current);
      if (value) updated.set(draftKey, value);
      else updated.delete(draftKey);
      return updated;
    });
  }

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
                approvalRequests={stream.approvalRequests}
                approvalMetadataLoading={
                  stream.hasPendingApproval &&
                  stream.approvalRequests.length === 0 &&
                  metadata.isLoading
                }
                approvalMetadataError={
                  stream.hasPendingApproval &&
                  stream.approvalRequests.length === 0 &&
                  metadata.isError
                }
                onReloadApprovalMetadata={() => metadata.refetch()}
                waitingForInputRunIds={stream.waitingForInputRunIds}
                onSubmitHumanInput={
                  editable && !busy ? submitHumanInput : undefined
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
        <div className="shrink-0 px-3 pt-2 pb-3" {...textOnlyPromptEvents}>
          {showReopenHint && (
            <p id={reopenHintId} className="text-muted-foreground mb-2 text-xs">
              {t.coordinationTasks.sendingReopensWorker}
            </p>
          )}
          {replyPrompt && (
            <p
              id={replyPromptId}
              className="mb-2 max-h-32 overflow-y-auto text-sm break-words whitespace-pre-wrap"
            >
              {replyPrompt}
            </p>
          )}
          <PromptInputProvider key={draftKey} initialInput={draft}>
            <SyncWorkerDraft draft={draft} />
            <PromptInput
              className="bg-background/85 rounded-2xl *:data-[slot='input-group']:rounded-2xl"
              maxFiles={0}
              onSubmit={async ({ text, files }) => {
                const message = text.trim();
                if (!message || files.length || busy)
                  throw new Error("Worker input is unavailable");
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
                updateDraft("", text);
              }}
            >
              <PromptInputBody>
                <PromptInputTextarea
                  className="max-h-36 min-h-16 text-sm"
                  maxLength={16384}
                  autoFocus={!showReplyComposer}
                  onChange={(event) => updateDraft(event.currentTarget.value)}
                  placeholder={
                    showReplyComposer
                      ? t.coordinationTasks.replyPlaceholder
                      : inputLabel
                  }
                  aria-label={inputLabel}
                  aria-describedby={
                    replyPrompt
                      ? replyPromptId
                      : showReopenHint
                        ? reopenHintId
                        : undefined
                  }
                />
              </PromptInputBody>
              <PromptInputFooter className="justify-end">
                {showReplyComposer ? (
                  <Button
                    type="submit"
                    variant="outline"
                    size="sm"
                    disabled={busy || !draft.trim()}
                  >
                    {t.coordinationTasks.replyToWorker}
                  </Button>
                ) : (
                  <>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={busy}
                      onClick={() => {
                        updateDraft("");
                        setComposerOpen(false);
                      }}
                    >
                      {t.common.cancel}
                    </Button>
                    <PromptInputSubmit
                      aria-label={t.sidecar.send}
                      className="rounded-full"
                      disabled={busy || !draft.trim()}
                      variant="outline"
                    />
                  </>
                )}
              </PromptInputFooter>
            </PromptInput>
          </PromptInputProvider>
        </div>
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
