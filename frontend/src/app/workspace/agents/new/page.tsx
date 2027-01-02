"use client";

import {
  ArrowLeftIcon,
  BotIcon,
  CheckCircleIcon,
  InfoIcon,
  MoreHorizontalIcon,
  SaveIcon,
} from "lucide-react";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import {
  PromptInput,
  PromptInputFooter,
  PromptInputSubmit,
  PromptInputTextarea,
} from "@/components/ai-elements/prompt-input";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { ArtifactsProvider } from "@/components/workspace/artifacts";
import { MessageList } from "@/components/workspace/messages";
import { ThreadContext } from "@/components/workspace/messages/context";
import type { Agent } from "@/core/agents";
import {
  AgentNameCheckError,
  AgentsApiDisabledError,
  checkAgentName,
  getAgent,
} from "@/core/agents/api";
import { useI18n } from "@/core/i18n/hooks";
import {
  buildHumanInputResponseText,
  type HitlApprovalRequest,
  type HitlApprovalResponse,
  type HumanInputRequest,
  type HumanInputResponse,
} from "@/core/messages/human-input";
import { safeLocalStorage } from "@/core/settings/local";
import {
  getToolResultStatus,
  useThreadMetadata,
  useThreadStream,
} from "@/core/threads/hooks";
import { uuid } from "@/core/utils/uuid";
import { isIMEComposing } from "@/lib/ime";
import { cn } from "@/lib/utils";

type Step = "name" | "chat";
type SetupAgentStatus = "idle" | "requested" | "completed";

const NAME_RE = /^[A-Za-z0-9-]+$/;
const SAVE_HINT_STORAGE_KEY = "deerflow.agent-create.save-hint-seen";
const AGENT_READ_RETRY_DELAYS_MS = [200, 500, 1_000, 2_000];

function wait(ms: number) {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

async function getAgentWithRetry(agentName: string) {
  for (const delay of [0, ...AGENT_READ_RETRY_DELAYS_MS]) {
    if (delay > 0) {
      await wait(delay);
    }

    try {
      return await getAgent(agentName);
    } catch {
      // Retry until the write settles or the attempts are exhausted.
    }
  }

  return null;
}

export default function NewAgentPage() {
  const { t } = useI18n();
  const router = useRouter();

  const [step, setStep] = useState<Step>("name");
  const [nameInput, setNameInput] = useState("");
  const [nameError, setNameError] = useState("");
  const [isCheckingName, setIsCheckingName] = useState(false);
  const [agentName, setAgentName] = useState("");
  const [agent, setAgent] = useState<Agent | null>(null);
  const [showSaveHint, setShowSaveHint] = useState(false);
  const [setupAgentStatus, setSetupAgentStatus] =
    useState<SetupAgentStatus>("idle");

  // Each Save or later setup result supersedes earlier read-back callbacks.
  const saveAttempt = useRef(0);
  // Set synchronously: a fast resume may finish before its promise settles.
  const reviewedSave = useRef<{
    requestId: string;
    attempt: number;
    approvedIds: string[];
  } | null>(null);
  useEffect(
    () => () => {
      saveAttempt.current += 1;
    },
    [],
  );

  const [acceptedSave, setAcceptedSave] = useState<{
    attempt: number;
    previousError: unknown;
  } | null>(null);
  const readBackSave = useCallback(
    (attempt: number) => {
      void getAgentWithRetry(agentName).then((fetched) => {
        if (saveAttempt.current !== attempt) {
          return;
        }
        if (fetched) {
          setSetupAgentStatus("completed");
          setAgent(fetched);
          return;
        }

        setSetupAgentStatus("idle");
        toast.error(t.agents.agentCreatedPendingRefresh);
      });
    },
    [agentName, t.agents.agentCreatedPendingRefresh],
  );

  const threadId = useMemo(() => uuid(), []);

  const metadata = useThreadMetadata(threadId, { enabled: step === "chat" });
  const {
    thread,
    sendMessage,
    approvalRequests,
    hasPendingApproval,
    submitHitlApproval,
  } = useThreadStream({
    threadId: undefined,
    displayThreadId: threadId,
    restInterrupts: metadata.data?.interrupts,
    restInterruptsLoading: metadata.isLoading,
    restInterruptsError: metadata.isError,
    restInterruptsUpdatedAt: metadata.dataUpdatedAt,
    context: {
      mode: "flash",
      is_bootstrap: true,
    },
    onFinish(state) {
      const review = reviewedSave.current;
      if (
        agent ||
        (review
          ? review.attempt !== saveAttempt.current
          : setupAgentStatus !== "requested")
      )
        return;

      const attempt = ++saveAttempt.current;
      const statuses = review
        ? review.approvedIds.map((id) =>
            getToolResultStatus(state.messages, "setup_agent", id),
          )
        : [getToolResultStatus(state.messages, "setup_agent")];
      // One successful reviewed call can persist the agent even when a
      // sibling fails. A rejection or a different call is never evidence.
      const resultStatus = statuses.includes("success")
        ? "success"
        : statuses.length && statuses.every((status) => status === "error")
          ? "error"
          : "pending";
      if (!agentName || resultStatus === "pending") {
        setSetupAgentStatus("idle");
        return;
      }
      if (resultStatus === "error") {
        setSetupAgentStatus("idle");
        toast.error(t.agents.agentSaveFailed);
        return;
      }
      readBackSave(attempt);
    },
  });
  useEffect(() => {
    // A successful approval submission acknowledges creation of the run, not
    // completion of setup_agent. Reconcile once, only after the run is terminal.
    if (
      acceptedSave?.attempt !== saveAttempt.current ||
      !thread.error ||
      thread.error === acceptedSave.previousError ||
      thread.isLoading ||
      hasPendingApproval
    ) {
      return;
    }
    setAcceptedSave(null);
    readBackSave(++saveAttempt.current);
  }, [
    acceptedSave,
    hasPendingApproval,
    readBackSave,
    thread.error,
    thread.isLoading,
  ]);

  useEffect(() => {
    if (typeof window === "undefined" || step !== "chat") {
      return;
    }
    if (safeLocalStorage.getItem(SAVE_HINT_STORAGE_KEY) === "1") {
      return;
    }
    setShowSaveHint(true);
    safeLocalStorage.setItem(SAVE_HINT_STORAGE_KEY, "1");
  }, [step]);

  const handleConfirmName = useCallback(async () => {
    const trimmed = nameInput.trim();
    if (!trimmed) return;
    if (!NAME_RE.test(trimmed)) {
      setNameError(t.agents.nameStepInvalidError);
      return;
    }

    setNameError("");
    setIsCheckingName(true);
    try {
      const result = await checkAgentName(trimmed);
      if (!result.available) {
        setNameError(t.agents.nameStepAlreadyExistsError);
        return;
      }
    } catch (err) {
      if (err instanceof AgentsApiDisabledError) {
        setNameError(t.agents.nameStepApiDisabledError);
      } else if (
        err instanceof AgentNameCheckError &&
        err.reason === "backend_unreachable"
      ) {
        setNameError(t.agents.nameStepNetworkError);
      } else if (
        err instanceof AgentNameCheckError &&
        err.reason === "request_failed"
      ) {
        // Surface the backend-provided detail (e.g. validation error) when
        // one is present, wrapped in a localised prefix so zh-CN users
        // don't see a bare English string next to the surrounding Chinese
        // UI. Falls back to the generic localised fallback when the backend
        // sent no detail — `err.message` is unreliable for this branch
        // because `checkAgentName` substitutes a generated fallback string
        // ("Failed to check agent name: ${statusText}") when `detail` is
        // missing, so testing `err.message` would always be truthy and the
        // generated fallback would leak through.
        setNameError(
          err.detail
            ? t.agents.nameStepCheckErrorWithDetail.replace(
                "{detail}",
                err.detail,
              )
            : t.agents.nameStepCheckError,
        );
      } else {
        setNameError(t.agents.nameStepCheckError);
      }
      return;
    } finally {
      setIsCheckingName(false);
    }

    setAgentName(trimmed);
    setStep("chat");
    await sendMessage(
      threadId,
      {
        text: t.agents.nameStepBootstrapMessage.replace("{name}", trimmed),
        files: [],
      },
      { agent_name: trimmed },
    );
  }, [
    nameInput,
    sendMessage,
    t.agents.nameStepAlreadyExistsError,
    t.agents.nameStepApiDisabledError,
    t.agents.nameStepNetworkError,
    t.agents.nameStepBootstrapMessage,
    t.agents.nameStepCheckError,
    t.agents.nameStepCheckErrorWithDetail,
    t.agents.nameStepInvalidError,
    threadId,
  ]);

  const handleNameKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter" && !isIMEComposing(e)) {
      e.preventDefault();
      void handleConfirmName();
    }
  };

  const handleChatSubmit = useCallback(
    async (text: string) => {
      const trimmed = text.trim();
      if (!trimmed || thread.isLoading || hasPendingApproval) return;
      await sendMessage(
        threadId,
        { text: trimmed, files: [] },
        { agent_name: agentName },
      );
    },
    [agentName, hasPendingApproval, sendMessage, thread.isLoading, threadId],
  );

  const handleSubmitHumanInput = useCallback(
    async (request: HumanInputRequest, response: HumanInputResponse) => {
      if (!agentName) {
        return false;
      }

      let sent = false;
      await sendMessage(
        threadId,
        {
          text: buildHumanInputResponseText(request, response),
          files: [],
        },
        { agent_name: agentName },
        {
          additionalKwargs: {
            hide_from_ui: true,
            human_input_response: response,
          },
          onSent: () => {
            sent = true;
          },
        },
      );
      return sent;
    },
    [agentName, sendMessage, threadId],
  );

  const handleSubmitApproval = useCallback(
    async (request: HitlApprovalRequest, responses: HitlApprovalResponse[]) => {
      const setupActions = request.actions.filter(
        (action) => action.tool_name === "setup_agent",
      );
      if (!setupActions.length || request.transport === "live") {
        return submitHitlApproval(threadId, request, responses);
      }
      if (reviewedSave.current?.requestId === request.request_id) return false;
      const approvedIds = setupActions
        .filter((action) =>
          responses.some(
            (response) =>
              response.tool_call_id === action.tool_call_id &&
              response.option_id !== "reject",
          ),
        )
        .map((action) => action.tool_call_id);
      const attempt = ++saveAttempt.current;
      reviewedSave.current = {
        requestId: request.request_id,
        attempt,
        approvedIds,
      };
      setSetupAgentStatus(approvedIds.length ? "requested" : "idle");
      const accepted = await submitHitlApproval(threadId, request, responses);
      if (attempt === saveAttempt.current) {
        if (!accepted) {
          reviewedSave.current = null;
          setSetupAgentStatus("idle");
        } else if (approvedIds.length) {
          setAcceptedSave({ attempt, previousError: thread.error });
        }
      }
      return accepted;
    },
    [submitHitlApproval, thread.error, threadId],
  );

  const handleSaveAgent = useCallback(async () => {
    if (
      !agentName ||
      agent ||
      thread.isLoading ||
      hasPendingApproval ||
      setupAgentStatus !== "idle"
    ) {
      return;
    }

    reviewedSave.current = null;
    const attempt = ++saveAttempt.current;
    setSetupAgentStatus("requested");
    setShowSaveHint(false);
    try {
      await sendMessage(
        threadId,
        { text: t.agents.saveCommandMessage, files: [] },
        { agent_name: agentName },
        { additionalKwargs: { hide_from_ui: true } },
      );
      if (saveAttempt.current === attempt) {
        toast.success(t.agents.saveRequested);
      }
    } catch (error) {
      if (saveAttempt.current !== attempt) {
        return;
      }
      saveAttempt.current += 1;
      setSetupAgentStatus("idle");
      toast.error(error instanceof Error ? error.message : String(error));
    }
  }, [
    agent,
    agentName,
    hasPendingApproval,
    sendMessage,
    setupAgentStatus,
    t.agents.saveCommandMessage,
    t.agents.saveRequested,
    thread.isLoading,
    threadId,
  ]);

  const header = (
    <header className="flex shrink-0 items-center justify-between gap-3 border-b px-4 py-3">
      <div className="flex items-center gap-3">
        <Button
          variant="ghost"
          size="icon-sm"
          onClick={() => router.push("/workspace/agents")}
        >
          <ArrowLeftIcon className="h-4 w-4" />
        </Button>
        <h1 className="text-sm font-semibold">{t.agents.createPageTitle}</h1>
      </div>

      {step === "chat" ? (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" size="icon-sm" aria-label={t.agents.more}>
              <MoreHorizontalIcon className="h-4 w-4" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuItem
              onSelect={() => void handleSaveAgent()}
              disabled={[
                Boolean(agent),
                thread.isLoading || hasPendingApproval,
                setupAgentStatus !== "idle",
              ].some(Boolean)}
            >
              <SaveIcon className="h-4 w-4" />
              {setupAgentStatus === "requested"
                ? t.agents.saving
                : t.agents.save}
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      ) : null}
    </header>
  );

  if (step === "name") {
    return (
      <div className="flex size-full flex-col">
        {header}
        <main className="flex flex-1 flex-col items-center justify-center px-4">
          <div className="w-full max-w-sm space-y-8">
            <div className="space-y-3 text-center">
              <div className="bg-primary/10 mx-auto flex h-14 w-14 items-center justify-center rounded-full">
                <BotIcon className="text-primary h-7 w-7" />
              </div>
              <div className="space-y-1">
                <h2 className="text-xl font-semibold">
                  {t.agents.nameStepTitle}
                </h2>
                <p className="text-muted-foreground text-sm">
                  {t.agents.nameStepHint}
                </p>
              </div>
            </div>

            <div className="space-y-3">
              <Input
                autoFocus
                placeholder={t.agents.nameStepPlaceholder}
                value={nameInput}
                onChange={(e) => {
                  setNameInput(e.target.value);
                  setNameError("");
                }}
                onKeyDown={handleNameKeyDown}
                className={cn(nameError && "border-destructive")}
              />
              {nameError ? (
                <p className="text-destructive text-sm">{nameError}</p>
              ) : null}
              <Button
                className="w-full"
                onClick={() => void handleConfirmName()}
                disabled={!nameInput.trim() || isCheckingName}
              >
                {t.agents.nameStepContinue}
              </Button>
            </div>
          </div>
        </main>
      </div>
    );
  }

  return (
    <ThreadContext.Provider value={{ thread }}>
      <ArtifactsProvider>
        <div className="flex size-full flex-col">
          {header}

          <main className="flex min-h-0 flex-1 flex-col">
            {showSaveHint ? (
              <div className="px-4 pt-4">
                <div className="mx-auto w-full max-w-(--container-width-md)">
                  <Alert>
                    <InfoIcon className="h-4 w-4" />
                    <AlertDescription>{t.agents.saveHint}</AlertDescription>
                  </Alert>
                </div>
              </div>
            ) : null}

            <div className="flex min-h-0 flex-1 justify-center">
              <MessageList
                className={cn("size-full", showSaveHint ? "pt-4" : "pt-10")}
                threadId={threadId}
                thread={thread}
                approvalRequests={approvalRequests}
                onSubmitApproval={handleSubmitApproval}
                approvalMetadataLoading={
                  hasPendingApproval && approvalRequests.length === 0
                }
                approvalMetadataError={
                  hasPendingApproval &&
                  approvalRequests.length === 0 &&
                  metadata.isError
                }
                onReloadApprovalMetadata={() => metadata.refetch()}
                onSubmitHumanInput={
                  agentName ? handleSubmitHumanInput : undefined
                }
              />
            </div>

            <div className="bg-background flex shrink-0 justify-center border-t px-4 py-4">
              <div className="w-full max-w-(--container-width-md)">
                {agent ? (
                  <div className="flex flex-col items-center gap-4 rounded-2xl border py-8 text-center">
                    <CheckCircleIcon className="text-primary h-10 w-10" />
                    <p className="font-semibold">{t.agents.agentCreated}</p>
                    <div className="flex gap-2">
                      <Button
                        onClick={() =>
                          router.push(
                            `/workspace/agents/${agentName}/chats/new`,
                          )
                        }
                      >
                        {t.agents.startChatting}
                      </Button>
                      <Button
                        variant="outline"
                        onClick={() => router.push("/workspace/agents")}
                      >
                        {t.agents.backToGallery}
                      </Button>
                    </div>
                  </div>
                ) : (
                  <PromptInput
                    disabled={thread.isLoading || hasPendingApproval}
                    onSubmit={({ text }) => void handleChatSubmit(text)}
                  >
                    <PromptInputTextarea
                      autoFocus
                      placeholder={t.agents.createPageSubtitle}
                      disabled={thread.isLoading || hasPendingApproval}
                    />
                    <PromptInputFooter className="justify-end">
                      <PromptInputSubmit
                        disabled={thread.isLoading || hasPendingApproval}
                      />
                    </PromptInputFooter>
                  </PromptInput>
                )}
              </div>
            </div>
          </main>
        </div>
      </ArtifactsProvider>
    </ThreadContext.Provider>
  );
}
