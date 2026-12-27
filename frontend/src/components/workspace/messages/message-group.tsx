import type { Message } from "@langchain/langgraph-sdk";
import {
  BookOpenTextIcon,
  CalendarClockIcon,
  CalendarX2Icon,
  ChevronUp,
  CoinsIcon,
  FileIcon,
  FilesIcon,
  FolderOpenIcon,
  GlobeIcon,
  LightbulbIcon,
  ListTodoIcon,
  MessageCircleQuestionMarkIcon,
  MessageSquareTextIcon,
  MonitorIcon,
  NotebookPenIcon,
  SearchIcon,
  SquareTerminalIcon,
  ShieldCheckIcon,
  WrenchIcon,
} from "lucide-react";
import { memo, useEffect, useMemo, useState } from "react";

import {
  ChainOfThought,
  ChainOfThoughtContent,
  ChainOfThoughtSearchResult,
  ChainOfThoughtSearchResults,
  ChainOfThoughtStep,
} from "@/components/ai-elements/chain-of-thought";
import { CodeBlock } from "@/components/ai-elements/code-block";
import { Button } from "@/components/ui/button";
import {
  buildWriteFileArtifactURL,
  resolveArtifactURL,
} from "@/core/artifacts/utils";
import { useI18n } from "@/core/i18n/hooks";
import { getToolCalls } from "@/core/messages/tool-calls";
import { isErrorToolMessage } from "@/core/messages/tool-error";
import { indexToolResults } from "@/core/messages/tool-result";
import { formatTokenCount } from "@/core/messages/usage";
import type { TokenDebugStep } from "@/core/messages/usage-model";
import {
  backgroundTaskReceiptOf,
  extractContentFromMessage,
  extractReasoningContentFromMessage,
  extractTextFromMessage,
} from "@/core/messages/utils";
import type { ArtifactEntry } from "@/core/threads/types";
import { stringArg } from "@/core/tools/utils";
import { extractTitleFromMarkdown } from "@/core/utils/markdown";
import { env } from "@/env";
import { cn, externalLinkClass } from "@/lib/utils";

import { useArtifacts } from "../artifacts";
import { useMaybeBrowserView } from "../browser-view";
import { useMaybeComputerView } from "../computer/context";
import { FlipDisplay } from "../flip-display";
import { Tooltip } from "../tooltip";

import { MarkdownContent } from "./markdown-content";
import {
  createMarkdownLinkComponent,
  isSafeHref,
  UnsafeLink,
} from "./markdown-link";
import { MessageReasoning } from "./message-reasoning";
import { ToolCallDetails } from "./tool-call-details";

const MAX_SEARCH_RESULT_SUMMARY_LENGTH = 1_000;
function normalizeSearchResultSummary(value: unknown) {
  if (typeof value !== "string") {
    return null;
  }
  const summary = value.trim();
  return summary === "" ? null : summary;
}

function truncateSearchResultSummary(summary: string) {
  if (summary.length <= MAX_SEARCH_RESULT_SUMMARY_LENGTH) {
    return summary;
  }

  let end = MAX_SEARCH_RESULT_SUMMARY_LENGTH - 1;
  const lastCodeUnit = summary.charCodeAt(end - 1);
  const nextCodeUnit = summary.charCodeAt(end);
  if (
    lastCodeUnit >= 0xd800 &&
    lastCodeUnit <= 0xdbff &&
    nextCodeUnit >= 0xdc00 &&
    nextCodeUnit <= 0xdfff
  ) {
    end -= 1;
  }
  return `${summary.slice(0, end)}…`;
}

interface MessageGroupProps {
  className?: string;
  messages: Message[];
  isLoading?: boolean;
  durationSeconds?: number;
  deferBrowserPreviews?: boolean;
  tokenDebugSteps?: TokenDebugStep[];
  showTokenDebugSummaries?: boolean;
  threadId?: string;
  toolArtifacts?: ArtifactEntry[];
  awaitingApproval?: boolean;
  sidecarSurface?: boolean;
}

function MessageGroupComponent({
  className,
  messages,
  isLoading = false,
  durationSeconds,
  deferBrowserPreviews = false,
  tokenDebugSteps = [],
  showTokenDebugSummaries = false,
  threadId,
  toolArtifacts,
  awaitingApproval = false,
  sidecarSurface = false,
}: MessageGroupProps) {
  const { t } = useI18n();
  const markdownComponents = useMemo(
    () => ({ a: createMarkdownLinkComponent(threadId) }),
    [threadId],
  );
  const [showAbove, setShowAbove] = useState(
    env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY === "true",
  );
  const [showLastThinking, setShowLastThinking] = useState(
    env.NEXT_PUBLIC_STATIC_WEBSITE_ONLY === "true",
  );
  const allSteps = useMemo(
    () => convertToSteps(messages, toolArtifacts),
    [messages, toolArtifacts],
  );
  // Keep the original messages and tool associations intact. Only the display
  // of clarification context moves outside the execution disclosure (#5503).
  const clarificationTextSteps = useMemo(
    () =>
      allSteps.filter(
        (step): step is CoTAssistantTextStep =>
          step.type === "assistantText" && step.isClarificationContext === true,
      ),
    [allSteps],
  );
  const steps = useMemo(
    () =>
      allSteps.filter(
        (step) => step.type !== "assistantText" || !step.isClarificationContext,
      ),
    [allSteps],
  );
  const stepIndexByStep = useMemo(
    () => new Map(steps.map((step, index) => [step, index] as const)),
    [steps],
  );
  const debugStepByMessageId = useMemo(
    () =>
      new Map(
        tokenDebugSteps.map(
          (step) => [step.messageId || step.id, step] as const,
        ),
      ),
    [tokenDebugSteps],
  );
  const toolCallCountByMessageId = useMemo(() => {
    const counts = new Map<string, number>();

    for (const step of steps) {
      if (step.type !== "toolCall" || !step.messageId) {
        continue;
      }

      counts.set(step.messageId, (counts.get(step.messageId) ?? 0) + 1);
    }

    return counts;
  }, [steps]);
  const lastToolCallStep = useMemo(() => {
    const filteredSteps = steps.filter((step) => step.type === "toolCall");
    return filteredSteps[filteredSteps.length - 1];
  }, [steps]);
  const aboveLastToolCallSteps = useMemo(() => {
    if (lastToolCallStep) {
      const index = stepIndexByStep.get(lastToolCallStep) ?? -1;
      return steps.slice(0, index);
    }
    return [];
  }, [lastToolCallStep, stepIndexByStep, steps]);
  const afterLastToolCallAssistantTextSteps = useMemo(() => {
    if (!lastToolCallStep) {
      return [];
    }
    const index = stepIndexByStep.get(lastToolCallStep) ?? -1;
    return steps
      .slice(index + 1)
      .filter((step) => step.type === "assistantText");
  }, [lastToolCallStep, stepIndexByStep, steps]);
  const collapsibleAboveLastToolCallSteps = useMemo(
    () =>
      aboveLastToolCallSteps.filter((step) => step.type !== "assistantText"),
    [aboveLastToolCallSteps],
  );
  const lastReasoningStep = useMemo(
    () => getTrailingReasoningStep(steps),
    [steps],
  );
  // Assistant text emitted after the trailing reasoning is the answer that
  // reasoning produced, so it renders below the reasoning disclosure. The
  // settled assistant bubble always paints reasoning above content, and the
  // streaming processing group has to agree or the two swap places the moment
  // the turn ends (#4576). Text emitted before that reasoning keeps its
  // earlier position.
  const belowLastReasoningAssistantTextSteps = useMemo(() => {
    if (!lastReasoningStep) {
      return [];
    }
    const index = stepIndexByStep.get(lastReasoningStep) ?? -1;
    return steps
      .slice(index + 1)
      .filter((step) => step.type === "assistantText");
  }, [lastReasoningStep, stepIndexByStep, steps]);
  const belowLastReasoningSteps = useMemo(
    () => new Set<CoTStep>(belowLastReasoningAssistantTextSteps),
    [belowLastReasoningAssistantTextSteps],
  );
  const firstEligibleDebugSummaryStepIndexByMessageId = useMemo(() => {
    const firstIndices = new Map<string, number>();

    if (!showTokenDebugSummaries) {
      return firstIndices;
    }

    for (const [index, step] of steps.entries()) {
      const messageId = step.messageId;
      if (!messageId || firstIndices.has(messageId)) {
        continue;
      }

      const debugStep = debugStepByMessageId.get(messageId);
      if (!debugStep) {
        continue;
      }

      const toolCallCount = toolCallCountByMessageId.get(messageId) ?? 0;
      if (!debugStep.sharedAttribution && toolCallCount > 0) {
        continue;
      }
      if (
        !debugStep.sharedAttribution &&
        toolCallCount === 0 &&
        debugStep.label === t.common.thinking &&
        debugStep.secondaryLabels.length === 0
      ) {
        continue;
      }

      firstIndices.set(messageId, index);
    }

    return firstIndices;
  }, [
    debugStepByMessageId,
    showTokenDebugSummaries,
    steps,
    t.common.thinking,
    toolCallCountByMessageId,
  ]);

  const renderDebugSummary = (
    messageId: string | undefined,
    stepIndex: number,
  ) => {
    if (!showTokenDebugSummaries || !messageId) {
      return null;
    }

    const debugStep = debugStepByMessageId.get(messageId);
    if (!debugStep) {
      return null;
    }
    if (
      firstEligibleDebugSummaryStepIndexByMessageId.get(messageId) !== stepIndex
    ) {
      return null;
    }

    return (
      <ChainOfThoughtStep
        key={`token-debug-${messageId}`}
        icon={CoinsIcon}
        label={
          <DebugStepLabel
            label={debugStep.label}
            token={formatDebugToken(debugStep, t)}
          />
        }
        description={
          debugStep.sharedAttribution
            ? t.tokenUsage.sharedAttribution
            : undefined
        }
      >
        {debugStep.secondaryLabels.length > 0 && (
          <ChainOfThoughtSearchResults>
            {debugStep.secondaryLabels.map((label, index) => (
              <ChainOfThoughtSearchResult
                key={`${debugStep.id}-${index}-${label}`}
              >
                {label}
              </ChainOfThoughtSearchResult>
            ))}
          </ChainOfThoughtSearchResults>
        )}
      </ChainOfThoughtStep>
    );
  };

  const renderToolCall = (
    step: CoTToolCallStep,
    options?: { isLast?: boolean },
  ) => {
    const debugStep =
      showTokenDebugSummaries && step.messageId
        ? debugStepByMessageId.get(step.messageId)
        : undefined;

    return (
      <ToolCall
        key={step.occurrenceId}
        {...step}
        threadId={threadId}
        isLast={options?.isLast}
        isLoading={isLoading}
        deferBrowserPreview={deferBrowserPreviews}
        sidecarSurface={sidecarSurface}
        showDetails={showTokenDebugSummaries}
        tokenDebugStep={
          debugStep && !debugStep.sharedAttribution ? debugStep : undefined
        }
      />
    );
  };

  const renderAssistantText = (step: CoTAssistantTextStep) => (
    <ChainOfThoughtStep
      key={step.id}
      icon={MessageSquareTextIcon}
      label={
        <MarkdownContent
          content={step.content}
          isLoading={isLoading}
          components={markdownComponents}
        />
      }
    ></ChainOfThoughtStep>
  );

  const renderStep = (step: CoTStep) => {
    const stepIndex = stepIndexByStep.get(step) ?? -1;
    if (step.type === "assistantText") {
      return [
        renderDebugSummary(step.messageId, stepIndex),
        renderAssistantText(step),
      ];
    }
    if (step.type === "reasoning") {
      return [
        renderDebugSummary(step.messageId, stepIndex),
        <ChainOfThoughtStep
          key={step.id}
          label={
            <MarkdownContent
              content={step.reasoning ?? ""}
              isLoading={isLoading}
              components={markdownComponents}
            />
          }
        ></ChainOfThoughtStep>,
      ];
    }

    return [
      renderDebugSummary(step.messageId, stepIndex),
      renderToolCall(step),
    ];
  };

  const lastReasoningDebugStep =
    showTokenDebugSummaries && lastReasoningStep?.messageId
      ? debugStepByMessageId.get(lastReasoningStep.messageId)
      : undefined;

  const processingPanel = steps.length > 0 && (
    <ChainOfThought
      className={cn("w-full gap-2 rounded-lg border p-0.5", className)}
      open={true}
    >
      {collapsibleAboveLastToolCallSteps.length > 0 && (
        <Button
          key="above"
          className="w-full items-start justify-start text-left"
          variant="ghost"
          onClick={() => setShowAbove(!showAbove)}
        >
          <ChainOfThoughtStep
            label={
              <span className="opacity-60">
                {showAbove
                  ? t.toolCalls.lessSteps
                  : t.toolCalls.moreSteps(
                      collapsibleAboveLastToolCallSteps.length,
                    )}
              </span>
            }
            icon={
              <ChevronUp
                className={cn(
                  "size-4 opacity-60 transition-transform duration-200",
                  showAbove ? "rotate-180" : "",
                )}
              />
            }
          ></ChainOfThoughtStep>
        </Button>
      )}
      {(lastToolCallStep ??
        steps.some(
          (step) =>
            step.type === "assistantText" && !belowLastReasoningSteps.has(step),
        )) && (
        <ChainOfThoughtContent className="px-4 pb-2">
          {(lastToolCallStep
            ? showAbove
              ? aboveLastToolCallSteps
              : aboveLastToolCallSteps.filter(
                  (step) => step.type === "assistantText",
                )
            : steps.filter(
                (step) =>
                  step.type === "assistantText" &&
                  !belowLastReasoningSteps.has(step),
              )
          ).flatMap(renderStep)}
          {lastToolCallStep && (
            <>
              {renderDebugSummary(
                lastToolCallStep.messageId,
                stepIndexByStep.get(lastToolCallStep) ?? -1,
              )}
              <FlipDisplay uniqueKey={lastToolCallStep.occurrenceId}>
                {renderToolCall(lastToolCallStep, { isLast: true })}
              </FlipDisplay>
              {afterLastToolCallAssistantTextSteps
                .filter((step) => !belowLastReasoningSteps.has(step))
                .flatMap(renderStep)}
            </>
          )}
        </ChainOfThoughtContent>
      )}
      {lastReasoningStep && (
        <>
          {renderDebugSummary(
            lastReasoningStep.messageId,
            stepIndexByStep.get(lastReasoningStep) ?? -1,
          )}
          {!isLoading && durationSeconds !== undefined ? (
            <MessageReasoning
              isLoading={false}
              durationSeconds={durationSeconds}
              tokenLabel={shouldInlineThinkingToken({
                debugStep: lastReasoningDebugStep,
                toolCallCount: lastReasoningStep.messageId
                  ? (toolCallCountByMessageId.get(
                      lastReasoningStep.messageId,
                    ) ?? 0)
                  : 0,
                enabled: showTokenDebugSummaries,
                thinkingLabel: t.common.thinking,
                t,
              })}
            >
              {lastReasoningStep.reasoning ?? ""}
            </MessageReasoning>
          ) : (
            <>
              <Button
                key={lastReasoningStep.id}
                className="w-full items-start justify-start text-left"
                variant="ghost"
                onClick={() => setShowLastThinking(!showLastThinking)}
              >
                <div className="flex w-full items-center justify-between">
                  <ChainOfThoughtStep
                    className="font-normal"
                    label={
                      <DebugStepLabel
                        label={t.common.thinking}
                        token={shouldInlineThinkingToken({
                          debugStep: lastReasoningDebugStep,
                          toolCallCount: lastReasoningStep.messageId
                            ? (toolCallCountByMessageId.get(
                                lastReasoningStep.messageId,
                              ) ?? 0)
                            : 0,
                          enabled: showTokenDebugSummaries,
                          thinkingLabel: t.common.thinking,
                          t,
                        })}
                      />
                    }
                    icon={LightbulbIcon}
                  ></ChainOfThoughtStep>
                  <div>
                    <ChevronUp
                      className={cn(
                        "text-muted-foreground size-4",
                        showLastThinking ? "" : "rotate-180",
                      )}
                    />
                  </div>
                </div>
              </Button>
              {showLastThinking && (
                <ChainOfThoughtContent className="px-4 pb-2">
                  <ChainOfThoughtStep
                    key={lastReasoningStep.id}
                    label={
                      <MarkdownContent
                        content={lastReasoningStep.reasoning ?? ""}
                        isLoading={isLoading}
                        components={markdownComponents}
                      />
                    }
                  ></ChainOfThoughtStep>
                </ChainOfThoughtContent>
              )}
            </>
          )}
          {belowLastReasoningAssistantTextSteps.length > 0 && (
            <ChainOfThoughtContent className="px-4 pb-2">
              {belowLastReasoningAssistantTextSteps.flatMap(renderStep)}
            </ChainOfThoughtContent>
          )}
        </>
      )}
    </ChainOfThought>
  );

  if (
    !awaitingApproval &&
    !processingPanel &&
    clarificationTextSteps.length === 0
  ) {
    return null;
  }

  return (
    <>
      {awaitingApproval ? (
        <p
          className="text-muted-foreground flex items-center gap-1.5 text-sm"
          data-testid="awaiting-approval"
          role="status"
        >
          <ShieldCheckIcon className="size-4" />
          {t.humanInput.approval.waiting}
        </p>
      ) : null}
      {processingPanel}
      {clarificationTextSteps.map((step) => (
        <div key={step.id} className="w-full">
          <MarkdownContent
            content={step.content}
            isLoading={isLoading}
            components={markdownComponents}
          />
        </div>
      ))}
    </>
  );
}

export const MessageGroup = memo(
  MessageGroupComponent,
  areMessageGroupPropsEqual,
);
MessageGroup.displayName = "MessageGroup";

function areMessageGroupPropsEqual(
  previous: MessageGroupProps,
  next: MessageGroupProps,
): boolean {
  if (next.isLoading) {
    return false;
  }
  return (
    previous.className === next.className &&
    previous.durationSeconds === next.durationSeconds &&
    Boolean(previous.isLoading) === Boolean(next.isLoading) &&
    Boolean(previous.awaitingApproval) === Boolean(next.awaitingApproval) &&
    Boolean(previous.sidecarSurface) === Boolean(next.sidecarSurface) &&
    Boolean(previous.deferBrowserPreviews) ===
      Boolean(next.deferBrowserPreviews) &&
    Boolean(previous.showTokenDebugSummaries) ===
      Boolean(next.showTokenDebugSummaries) &&
    previous.threadId === next.threadId &&
    sameReferences(previous.messages, next.messages) &&
    sameReferences(previous.toolArtifacts, next.toolArtifacts) &&
    sameReferences(previous.tokenDebugSteps, next.tokenDebugSteps)
  );
}

function sameReferences<T>(
  previous: readonly T[] | undefined,
  next: readonly T[] | undefined,
): boolean {
  if (previous === next) {
    return true;
  }
  const previousItems = previous ?? [];
  const nextItems = next ?? [];
  return (
    previousItems.length === nextItems.length &&
    previousItems.every((item, index) => item === nextItems[index])
  );
}

function formatDebugToken(
  debugStep: TokenDebugStep,
  t: ReturnType<typeof useI18n>["t"],
) {
  return debugStep.usage
    ? `${formatTokenCount(debugStep.usage.totalTokens)} ${t.tokenUsage.label}`
    : t.tokenUsage.unavailableShort;
}

function shouldInlineThinkingToken({
  debugStep,
  toolCallCount,
  enabled,
  thinkingLabel,
  t,
}: {
  debugStep?: TokenDebugStep;
  toolCallCount: number;
  enabled: boolean;
  thinkingLabel: string;
  t: ReturnType<typeof useI18n>["t"];
}) {
  if (
    !enabled ||
    !debugStep ||
    debugStep.sharedAttribution ||
    toolCallCount > 0 ||
    debugStep.label !== thinkingLabel
  ) {
    return null;
  }

  return formatDebugToken(debugStep, t);
}

function DebugStepLabel({
  label,
  token,
}: {
  label: React.ReactNode;
  token?: string | null;
}) {
  return (
    <div className="flex items-center justify-between gap-3">
      <div className="min-w-0 flex-1">{label}</div>
      {token ? (
        <div className="text-muted-foreground shrink-0 font-mono text-[11px]">
          {token}
        </div>
      ) : null}
    </div>
  );
}

function browserToolLabel(
  name: string,
  args: Record<string, unknown>,
  t: ReturnType<typeof useI18n>["t"],
): string {
  switch (name) {
    case "browser_navigate":
      return typeof args.url === "string"
        ? t.toolCalls.browserNavigate(args.url)
        : t.toolCalls.browserNavigateGeneric;
    case "browser_click":
      return t.toolCalls.browserClick;
    case "browser_type":
      return t.toolCalls.browserType;
    case "browser_snapshot":
      return t.toolCalls.browserSnapshot;
    case "browser_get_text":
      return t.toolCalls.browserGetText;
    case "browser_back":
      return t.toolCalls.browserBack;
    case "browser_screenshot":
      return t.toolCalls.browserScreenshot;
    case "browser_close":
      return t.toolCalls.browserClose;
    default:
      return t.toolCalls.useTool(name);
  }
}

const SCHEDULE_TASK_LABEL_KEYS = {
  create: "scheduleTaskCreate",
  update: "scheduleTaskUpdate",
  list: "scheduleTaskList",
  pause: "scheduleTaskPause",
  resume: "scheduleTaskResume",
  delete: "scheduleTaskDelete",
  note: "scheduleTaskNote",
  trial: "scheduleTaskTrial",
} as const;

/**
 * Human step labels for the scheduler tools ("Scheduled a task", "Paused this
 * scheduled task …"), never `Use "schedule_task" tool`. `result` is the parsed
 * tool result when it has arrived; a coded error or unparsable text reads as
 * a failed change.
 */
export function scheduleToolLabel(
  name: string,
  args: Record<string, unknown> | null | undefined,
  result: string | Record<string, unknown> | undefined,
  t: ReturnType<typeof useI18n>["t"],
  failed = false,
): string | null {
  if (name !== "schedule_task" && name !== "stop_scheduled_task") {
    return null;
  }
  if (failed) return t.toolCalls.scheduleTaskFailed;
  if (result == null || (typeof result === "string" && !result.trim())) {
    return name === "stop_scheduled_task"
      ? t.toolCalls.stopScheduledTaskPending
      : t.toolCalls.scheduleTaskPending;
  }
  // Both tools return an object; a missing or invalid response cannot confirm
  // that the requested operation succeeded.
  if (
    typeof result !== "object" ||
    Array.isArray(result) ||
    "error" in result ||
    "code" in result
  ) {
    return t.toolCalls.scheduleTaskFailed;
  }
  if (name === "stop_scheduled_task") {
    return t.toolCalls.stopScheduledTask;
  }
  const action = args?.action;
  const key =
    typeof action === "string" &&
    Object.hasOwn(SCHEDULE_TASK_LABEL_KEYS, action)
      ? SCHEDULE_TASK_LABEL_KEYS[
          action as keyof typeof SCHEDULE_TASK_LABEL_KEYS
        ]
      : "scheduleTaskGeneric";
  return t.toolCalls[key];
}

function computerToolLabel(
  name: string,
  args: Record<string, unknown>,
  t: ReturnType<typeof useI18n>["t"],
) {
  const copy = t.computerUse.tools;
  switch (name) {
    case "computer_setup_status":
      return copy.setupStatus;
    case "computer_session_start":
      return copy.sessionStart;
    case "computer_install":
      return copy.install;
    case "computer_observe":
      return copy.observe;
    case "computer_click":
      return copy.click;
    case "computer_type":
      // The typed text stays in the details view, not in the step label.
      return copy.type;
    case "computer_type_secret":
      // The consent-gated secret step gets its own label; only the reference
      // name is in its arguments, and it stays in the details view.
      return copy.typeSecret;
    case "computer_key": {
      const key = stringArg(args, "key");
      return key ? copy.key(key) : copy.keyGeneric;
    }
    case "computer_scroll":
      return copy.scroll;
    case "computer_drag":
      return copy.drag;
    case "computer_request_takeover":
      return copy.requestTakeover;
    case "computer_session_close":
      return copy.sessionClose;
    default:
      return copy.generic;
  }
}

/** Reveals the live desktop panel while the thread has an active session. */
function ShowLiveDesktopLink() {
  const { t } = useI18n();
  const computerView = useMaybeComputerView();
  if (!computerView?.session?.active) {
    return null;
  }
  return (
    <Button
      className="text-muted-foreground h-auto px-0"
      size="sm"
      type="button"
      variant="link"
      onClick={computerView.showPanel}
    >
      {t.computerUse.tools.showLiveDesktop}
    </Button>
  );
}

// Shared routing for result conversion and specialized rendering.
function getToolCallKind(name: string) {
  if (name.startsWith("browser_")) return "browser";
  if (name.startsWith("computer_")) return "computer";
  switch (name) {
    case "web_search":
    case "image_search":
    case "web_fetch":
    case "ls":
    case "read_file":
    case "write_file":
    case "str_replace":
    case "bash":
    case "ask_clarification":
    case "write_todos":
    case "schedule_task":
    case "stop_scheduled_task":
      return name;
    default:
      return "generic";
  }
}

function ToolCall({
  id,
  messageId,
  name,
  args,
  result,
  isLast = false,
  isLoading = false,
  deferBrowserPreview = false,
  sidecarSurface = false,
  tokenDebugStep,
  showDetails = false,
  resultMessage,
  browserView,
  artifacts,
  threadId,
}: {
  id?: string;
  messageId?: string;
  name: string;
  args: Record<string, unknown>;
  result?: string | Record<string, unknown>;
  isLast?: boolean;
  isLoading?: boolean;
  deferBrowserPreview?: boolean;
  sidecarSurface?: boolean;
  tokenDebugStep?: TokenDebugStep;
  showDetails?: boolean;
  resultMessage?: Extract<Message, { type: "tool" }>;
  browserView?: BrowserViewMeta;
  artifacts?: ArtifactEntry[];
  threadId?: string;
}) {
  const { t } = useI18n();
  const kind = getToolCallKind(name);
  const { setOpen, autoOpen, autoSelect, selectedArtifact, select } =
    useArtifacts();
  const browserViewPanel = useMaybeBrowserView();
  const tokenLabel = tokenDebugStep
    ? formatDebugToken(tokenDebugStep, t)
    : null;
  const failed = resultMessage ? isErrorToolMessage(resultMessage) : false;
  const schedulerTool =
    kind === "schedule_task" || kind === "stop_scheduled_task";
  const resolveLabel = (fallback: React.ReactNode) => {
    const label = tokenDebugStep ? (
      <DebugStepLabel label={tokenDebugStep.label} token={tokenLabel} />
    ) : (
      fallback
    );
    if (!failed || (schedulerTool && !tokenDebugStep)) return label;
    return (
      <>
        {label}
        <span className="text-destructive ml-2 text-xs" role="status">
          {t.toolCalls.failed}
        </span>
      </>
    );
  };
  const writeFilePath =
    (kind === "write_file" || kind === "str_replace") &&
    typeof args.path === "string"
      ? args.path
      : undefined;
  const writeFileArtifactUrl = writeFilePath
    ? buildWriteFileArtifactURL({
        filepath: writeFilePath,
        messageId,
        toolCallId: id,
      })
    : null;
  const autoOpenArtifactUrl =
    !sidecarSurface &&
    isLoading &&
    isLast &&
    autoOpen &&
    autoSelect &&
    writeFileArtifactUrl &&
    !result
      ? writeFileArtifactUrl
      : null;

  useEffect(() => {
    if (!autoOpenArtifactUrl || selectedArtifact === autoOpenArtifactUrl) {
      return;
    }

    const timeout = window.setTimeout(() => {
      select(autoOpenArtifactUrl, true);
      setOpen(true);
    }, 100);

    return () => window.clearTimeout(timeout);
  }, [autoOpenArtifactUrl, select, selectedArtifact, setOpen]);

  if (kind === "browser") {
    const shot = browserView?.screenshot;
    const previewUrl =
      shot && threadId ? resolveArtifactURL(shot, threadId) : undefined;
    return (
      <ChainOfThoughtStep
        key={id}
        label={resolveLabel(browserToolLabel(name, args, t))}
        icon={MonitorIcon}
      >
        {previewUrl && !deferBrowserPreview && (
          <button
            type="button"
            className="border-border mt-1 block w-full max-w-md cursor-pointer overflow-hidden rounded-lg border"
            onClick={() => {
              if (!shot) {
                return;
              }
              if (browserViewPanel) {
                browserViewPanel.pushFrame({
                  screenshot: shot,
                  url: browserView?.url,
                  title: browserView?.title,
                });
                browserViewPanel.openPanel();
              } else {
                select(shot);
                setOpen(true);
              }
            }}
          >
            <img
              className="w-full object-contain"
              src={previewUrl}
              alt={browserView?.title ?? "browser view"}
              loading="lazy"
              decoding="async"
            />
            {browserView?.url && (
              <div className="text-muted-foreground bg-muted/40 truncate px-2 py-1 text-left text-[11px]">
                {browserView.url}
              </div>
            )}
          </button>
        )}
      </ChainOfThoughtStep>
    );
  } else if (kind === "computer") {
    // Desktop results carry no screen content, so the step links to the live
    // panel instead of a screenshot preview.
    return (
      <ChainOfThoughtStep
        key={id}
        label={resolveLabel(computerToolLabel(name, args, t))}
        icon={MonitorIcon}
      >
        {isLast ? <ShowLiveDesktopLink /> : null}
        {showDetails && (
          <ToolCallDetails
            name={name}
            callId={id}
            args={args}
            resultMessage={resultMessage}
          />
        )}
      </ChainOfThoughtStep>
    );
  } else if (kind === "web_search") {
    let label: React.ReactNode = t.toolCalls.searchForRelatedInfo;
    if (typeof args.query === "string") {
      label = t.toolCalls.searchOnWebFor(args.query);
    }
    const results = Array.isArray(result)
      ? result
      : typeof result === "object" && result !== null
        ? result.results
        : undefined;
    const sources = Array.isArray(results)
      ? results.filter(
          (
            item: unknown,
          ): item is {
            title: string;
            url: string;
            snippet?: unknown;
            content?: unknown;
          } =>
            typeof item === "object" &&
            item !== null &&
            "title" in item &&
            typeof item.title === "string" &&
            "url" in item &&
            typeof item.url === "string",
        )
      : [];
    return (
      <ChainOfThoughtStep
        key={id}
        label={resolveLabel(label)}
        icon={SearchIcon}
      >
        {sources.length > 0 && (
          <ul
            role="list"
            className="flex w-full min-w-0 list-none flex-col items-stretch gap-2"
          >
            {/* Tool args and results are model- or provider-controlled, so
                every tool link passes the same scheme allowlist as markdown
                links and degrades to the same UnsafeLink marker. */}
            {sources.map((item, index) => {
              const displayUrl = item.url.replace(
                /[\u061C\u200E\u200F\u202A-\u202E\u2066-\u2069]/g,
                (character) => encodeURIComponent(character),
              );
              const displayTitle = item.title.trim() ? item.title : displayUrl;
              const summary =
                normalizeSearchResultSummary(item.snippet) ??
                normalizeSearchResultSummary(item.content);
              const displaySnippet =
                summary === null ? null : truncateSearchResultSummary(summary);
              return (
                <li
                  key={`${index}:${item.url}`}
                  className="block min-w-0 space-y-1 text-xs"
                >
                  {isSafeHref(item.url) ? (
                    <a
                      href={item.url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className={cn(
                        externalLinkClass,
                        "block min-w-0 [overflow-wrap:anywhere]",
                      )}
                    >
                      {displayTitle}
                    </a>
                  ) : (
                    <UnsafeLink
                      href={item.url}
                      className="block min-w-0 [overflow-wrap:anywhere]"
                    >
                      {displayTitle}
                    </UnsafeLink>
                  )}
                  <bdi
                    dir="ltr"
                    className="text-muted-foreground block min-w-0 [overflow-wrap:anywhere]"
                  >
                    {displayUrl}
                  </bdi>
                  {displaySnippet !== null && (
                    <div className="text-muted-foreground line-clamp-3 min-w-0 leading-5 [overflow-wrap:anywhere]">
                      {displaySnippet}
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </ChainOfThoughtStep>
    );
  } else if (kind === "image_search") {
    let label: React.ReactNode = t.toolCalls.searchForRelatedImages;
    if (typeof args.query === "string") {
      label = t.toolCalls.searchForRelatedImagesFor(args.query);
    }
    const results = (
      result as {
        results: {
          source_url: string;
          thumbnail_url: string;
          image_url: string;
          title: string;
        }[];
      }
    )?.results;
    return (
      <ChainOfThoughtStep
        key={id}
        label={resolveLabel(label)}
        icon={SearchIcon}
      >
        {Array.isArray(results) && (
          <ChainOfThoughtSearchResults>
            {Array.isArray(results) &&
              results.map((item) => {
                const thumbnail = (
                  <div className="bg-accent size-24">
                    <img
                      className="size-full object-cover"
                      src={item.thumbnail_url}
                      alt={item.title}
                      width={100}
                      height={100}
                    />
                  </div>
                );
                return (
                  <Tooltip key={item.image_url} content={item.title}>
                    {isSafeHref(item.source_url) ? (
                      <a
                        className="size-24 overflow-hidden rounded-lg object-cover"
                        href={item.source_url}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        {thumbnail}
                      </a>
                    ) : (
                      <UnsafeLink
                        href={item.source_url}
                        className="size-24 overflow-hidden rounded-lg"
                      >
                        {thumbnail}
                      </UnsafeLink>
                    )}
                  </Tooltip>
                );
              })}
          </ChainOfThoughtSearchResults>
        )}
      </ChainOfThoughtStep>
    );
  } else if (kind === "web_fetch") {
    // Models occasionally emit non-string args mid-stream; an object here
    // would reach the JSX below and throw.
    const url = typeof args.url === "string" ? args.url : undefined;
    let title = url;
    if (typeof result === "string") {
      const potentialTitle = extractTitleFromMarkdown(result);
      if (potentialTitle && potentialTitle.toLowerCase() !== "untitled") {
        title = potentialTitle;
      }
    }
    return (
      <ChainOfThoughtStep
        key={id}
        label={resolveLabel(t.toolCalls.viewWebPage)}
        icon={GlobeIcon}
      >
        <ChainOfThoughtSearchResult>
          {url &&
            (isSafeHref(url) ? (
              <a
                href={url}
                target="_blank"
                rel="noopener noreferrer"
                className="cursor-pointer"
              >
                {title}
              </a>
            ) : (
              <UnsafeLink href={url}>{title}</UnsafeLink>
            ))}
        </ChainOfThoughtSearchResult>
      </ChainOfThoughtStep>
    );
  } else if (kind === "ls") {
    const description =
      stringArg(args, "description") ?? t.toolCalls.listFolder;
    const path = stringArg(args, "path");
    return (
      <ChainOfThoughtStep
        key={id}
        label={resolveLabel(description)}
        icon={FolderOpenIcon}
      >
        {path && (
          <ChainOfThoughtSearchResult className="cursor-pointer">
            {path}
          </ChainOfThoughtSearchResult>
        )}
      </ChainOfThoughtStep>
    );
  } else if (kind === "read_file") {
    const description = stringArg(args, "description") ?? t.toolCalls.readFile;
    const path = stringArg(args, "path");
    return (
      <ChainOfThoughtStep
        key={id}
        label={resolveLabel(description)}
        icon={BookOpenTextIcon}
      >
        {path && (
          <ChainOfThoughtSearchResult className="cursor-pointer">
            {path}
          </ChainOfThoughtSearchResult>
        )}
      </ChainOfThoughtStep>
    );
  } else if (kind === "write_file" || kind === "str_replace") {
    const description = stringArg(args, "description") ?? t.toolCalls.writeFile;

    return (
      <ChainOfThoughtStep
        key={id}
        className={writeFileArtifactUrl ? "cursor-pointer" : undefined}
        label={resolveLabel(description)}
        icon={NotebookPenIcon}
        onClick={() => {
          if (!writeFileArtifactUrl) {
            return;
          }
          select(writeFileArtifactUrl);
          setOpen(true);
        }}
      >
        {writeFilePath && (
          <ChainOfThoughtSearchResult className="cursor-pointer">
            {writeFilePath}
          </ChainOfThoughtSearchResult>
        )}
      </ChainOfThoughtStep>
    );
  } else if (kind === "bash") {
    const description = stringArg(args, "description");
    if (!description) {
      return (
        <ChainOfThoughtStep
          key={id}
          label={resolveLabel(t.toolCalls.executeCommand)}
          icon={SquareTerminalIcon}
        />
      );
    }
    const command = stringArg(args, "command");
    return (
      <ChainOfThoughtStep
        key={id}
        label={resolveLabel(description)}
        icon={SquareTerminalIcon}
      >
        {command && (
          <CodeBlock
            className="mx-0 cursor-pointer border-none px-0"
            showLineNumbers={false}
            language="bash"
            code={command}
          />
        )}
      </ChainOfThoughtStep>
    );
  } else if (kind === "ask_clarification") {
    return (
      <ChainOfThoughtStep
        key={id}
        label={resolveLabel(t.toolCalls.needYourHelp)}
        icon={MessageCircleQuestionMarkIcon}
      ></ChainOfThoughtStep>
    );
  } else if (kind === "write_todos") {
    return (
      <ChainOfThoughtStep
        key={id}
        label={resolveLabel(t.toolCalls.writeTodos)}
        icon={ListTodoIcon}
      ></ChainOfThoughtStep>
    );
  } else if (kind === "schedule_task" || kind === "stop_scheduled_task") {
    const stop = kind === "stop_scheduled_task";
    return (
      <ChainOfThoughtStep
        key={id}
        label={resolveLabel(scheduleToolLabel(name, args, result, t, failed))}
        icon={stop ? CalendarX2Icon : CalendarClockIcon}
        className={stop ? "text-sky-700 dark:text-sky-400" : undefined}
        data-testid={stop ? "scheduled-stop-step" : undefined}
      >
        {showDetails && (
          <ToolCallDetails
            name={name}
            callId={id}
            args={args}
            resultMessage={resultMessage}
          />
        )}
      </ChainOfThoughtStep>
    );
  } else {
    const description = stringArg(args, "description");
    return (
      <ChainOfThoughtStep
        key={id}
        label={resolveLabel(description ?? t.toolCalls.useTool(name))}
        icon={WrenchIcon}
      >
        {renderArtifactBadges(artifacts)}
        {showDetails && (
          <ToolCallDetails
            name={name}
            callId={id}
            args={args}
            resultMessage={resultMessage}
          />
        )}
      </ChainOfThoughtStep>
    );
  }
}

function renderArtifactBadges(artifacts?: ArtifactEntry[]) {
  if (!artifacts || artifacts.length === 0) {
    return null;
  }
  return (
    <div className="artifact-badges mt-1 flex flex-wrap gap-1">
      {artifacts.map((a) => (
        <span
          key={a.handle}
          className="border-border bg-muted text-muted-foreground inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-xs"
          title={a.real_ref}
        >
          {a.artifact_type === "file" ? (
            <FileIcon className="size-3" />
          ) : (
            <FilesIcon className="size-3" />
          )}
          {a.display_name}
          <code>{a.handle}</code>
        </span>
      ))}
    </div>
  );
}

interface GenericCoTStep<T extends string = string> {
  id?: string;
  messageId?: string;
  type: T;
}

interface CoTReasoningStep extends GenericCoTStep<"reasoning"> {
  message: Message;
  reasoning: string | null;
}

interface CoTToolCallStep extends GenericCoTStep<"toolCall"> {
  occurrenceId: string;
  name: string;
  args: Record<string, unknown>;
  result?: string;
  resultMessage?: Extract<Message, { type: "tool" }>;
  browserView?: BrowserViewMeta;
  artifacts?: ArtifactEntry[];
}

interface CoTAssistantTextStep extends GenericCoTStep<"assistantText"> {
  isClarificationContext?: boolean;
  content: string;
}

type CoTStep = CoTAssistantTextStep | CoTReasoningStep | CoTToolCallStep;

interface BrowserViewMeta {
  screenshot: string;
  url?: string;
  title?: string;
}

function indexToolCallData(messages: Message[]) {
  const toolCallResults = new Map<string, string>();
  const browserViews = new Map<string, BrowserViewMeta>();
  const resultMessages = new Map<string, Extract<Message, { type: "tool" }>>();
  for (const [ownerIndex, results] of indexToolResults(messages)) {
    for (const message of results) {
      if (message.type !== "tool" || !message.tool_call_id) {
        continue;
      }

      const toolCallId = `${ownerIndex}:${message.tool_call_id}`;
      if (!resultMessages.has(toolCallId))
        resultMessages.set(toolCallId, message);
      if (!toolCallResults.has(toolCallId)) {
        const result = extractTextFromMessage(message);
        if (result) {
          toolCallResults.set(toolCallId, result);
          resultMessages.set(toolCallId, message);
        }
      }

      if (!browserViews.has(toolCallId)) {
        const browserView = (
          message.additional_kwargs as
            | { browser_view?: BrowserViewMeta }
            | undefined
        )?.browser_view;
        if (browserView && typeof browserView.screenshot === "string") {
          browserViews.set(toolCallId, browserView);
        }
      }
    }
  }

  return { browserViews, toolCallResults, resultMessages };
}

function convertToSteps(
  messages: Message[],
  toolArtifacts?: ArtifactEntry[],
): CoTStep[] {
  const steps: CoTStep[] = [];
  const { browserViews, toolCallResults, resultMessages } =
    indexToolCallData(messages);
  const artifactsByToolCallId = new Map<string, ArtifactEntry[]>();
  for (const entry of toolArtifacts ?? []) {
    const key = entry.tool_call_id;
    artifactsByToolCallId.set(key, [
      ...(artifactsByToolCallId.get(key) ?? []),
      entry,
    ]);
  }
  for (const [messageIndex, message] of messages.entries()) {
    if (message.type === "ai") {
      // Reasoning precedes the answer text it produced, so it is pushed first:
      // step order is what the group renders in, and a message carrying both
      // would otherwise paint its answer above its own thinking (#4576).
      const reasoning = extractReasoningContentFromMessage(message);
      if (reasoning) {
        const step: CoTReasoningStep = {
          id: message.id,
          messageId: message.id,
          type: "reasoning",
          message,
          reasoning,
        };
        steps.push(step);
      }
      const toolCalls = getToolCalls(message);
      const content = extractContentFromMessage(message);
      if (content) {
        steps.push({
          id: `${message.id ?? `ai-${messageIndex}`}-content`,
          messageId: message.id,
          type: "assistantText",
          content,
          isClarificationContext: toolCalls.some(
            (toolCall) => toolCall.name === "ask_clarification",
          ),
        });
      }
      for (const tool_call of toolCalls) {
        if (tool_call.name === "task") {
          continue;
        }
        const step: CoTToolCallStep = {
          id: tool_call.id,
          occurrenceId: JSON.stringify([
            message.id ?? `ai-${messageIndex}`,
            tool_call.id,
          ]),
          messageId: message.id,
          type: "toolCall",
          name: tool_call.name,
          args: tool_call.args,
        };
        const toolCallId = tool_call.id;
        if (toolCallId) {
          const occurrence = `${messageIndex}:${toolCallId}`;
          const toolCallResult = toolCallResults.get(occurrence);
          step.resultMessage = resultMessages.get(occurrence);
          if (
            step.resultMessage &&
            backgroundTaskReceiptOf(step.resultMessage)
          ) {
            continue;
          }
          // Generic details preserve received text; specialized tools retain their parsing.
          if (toolCallResult && getToolCallKind(tool_call.name) !== "generic") {
            try {
              const json = JSON.parse(toolCallResult);
              step.result = json;
            } catch {
              step.result = toolCallResult;
            }
          }
          step.browserView = browserViews.get(occurrence);
          const artifacts = artifactsByToolCallId.get(toolCallId);
          if (artifacts) {
            step.artifacts = artifacts;
          }
        }
        steps.push(step);
      }
    }
  }
  return steps;
}

// Use the same selection for rendering and duration ownership: reasoning that
// precedes the final tool remains inside the execution timeline, not this header.
function getTrailingReasoningStep(steps: CoTStep[]) {
  const lastToolCall = [...steps]
    .reverse()
    .find((step) => step.type === "toolCall");
  if (lastToolCall) {
    return steps
      .slice(steps.indexOf(lastToolCall) + 1)
      .find((step) => step.type === "reasoning");
  }
  return [...steps].reverse().find((step) => step.type === "reasoning");
}

export function getMessageGroupReasoningMessage(messages: Message[]) {
  return getTrailingReasoningStep(convertToSteps(messages))?.message;
}
