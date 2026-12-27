import type { Message } from "@langchain/langgraph-sdk";
import {
  CheckCircleIcon,
  ChevronUp,
  ClipboardListIcon,
  Loader2Icon,
  SparklesIcon,
  WrenchIcon,
  XCircleIcon,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";

import {
  ChainOfThought,
  ChainOfThoughtContent,
  ChainOfThoughtStep,
} from "@/components/ai-elements/chain-of-thought";
import { Shimmer } from "@/components/ai-elements/shimmer";
import { Button } from "@/components/ui/button";
import { ShineBorder } from "@/components/ui/shine-border";
import { readKnowledgeSources } from "@/core/citations/sources";
import { useI18n } from "@/core/i18n/hooks";
import { hasToolCalls } from "@/core/messages/utils";
import { useModels } from "@/core/models/hooks";
import {
  streamdownPluginsWithoutRawHtml,
  streamdownWordAnimation,
} from "@/core/streamdown";
import {
  SafeStreamdown,
  toStreamdownComponents,
} from "@/core/streamdown/components";
import type { Subtask } from "@/core/tasks";
import { fetchSubtaskSteps } from "@/core/tasks/api";
import { useSubtask, useUpdateSubtask } from "@/core/tasks/context";
import { liveSubtaskKey } from "@/core/tasks/lifecycle";
import {
  formatSubtaskTokenUsage,
  resolveSubtaskModelLabel,
} from "@/core/tasks/presentation";
import { stepsForDisplay } from "@/core/tasks/steps";
import { resolveRenderedSubtask } from "@/core/tasks/subtask-render";
import { isTerminalSubtaskStatus } from "@/core/tasks/subtask-update";
import { explainLastToolCall } from "@/core/tools/utils";
import { cn } from "@/lib/utils";

import { CitationLink } from "../citations/citation-link";
import { FlipDisplay } from "../flip-display";

import { MarkdownContent } from "./markdown-content";
import { createMarkdownLinkComponent } from "./markdown-link";

export function SubtaskCard({
  className,
  taskId,
  allowLegacyLive = true,
  allowLegacySteps = false,
  dispatchMessageId,
  threadId,
  runId,
  isLoading,
  fallbackTask,
  resultMessage,
}: {
  className?: string;
  taskId: string;
  allowLegacyLive?: boolean;
  allowLegacySteps?: boolean;
  dispatchMessageId?: string;
  threadId?: string;
  runId?: string;
  isLoading: boolean;
  fallbackTask: Subtask;
  resultMessage?: Message;
}) {
  const { t } = useI18n();
  const reportSources = useMemo(
    () =>
      resultMessage?.type === "tool" &&
      resultMessage.name === "task" &&
      resultMessage.tool_call_id === taskId
        ? readKnowledgeSources([resultMessage])
        : [],
    [resultMessage, taskId],
  );
  const reportComponents = useMemo(
    () => ({
      a: createMarkdownLinkComponent(threadId, reportSources),
    }),
    [reportSources, threadId],
  );
  const [collapsed, setCollapsed] = useState(true);
  const [unavailableRun, setUnavailableRun] = useState<string>();
  const taskKey = fallbackTask.id;
  const history = useSubtask(taskKey);
  const scoped = useSubtask(liveSubtaskKey(taskId, dispatchMessageId));
  const legacy = useSubtask(liveSubtaskKey(taskId));
  const live =
    (dispatchMessageId ? scoped : undefined) ??
    (allowLegacyLive ? legacy : undefined);
  // A previously unique call can become ambiguous as history changes.
  const cachedDispatch = history?.steps?.[0]?.dispatch_message_id;
  const sameDispatch = cachedDispatch
    ? cachedDispatch === dispatchMessageId
    : allowLegacySteps;
  const cached =
    runId &&
    (!history?.stepsRunId || (history.stepsRunId === runId && sameDispatch))
      ? history
      : undefined;
  const task =
    live || allowLegacyLive
      ? resolveRenderedSubtask(
          resolveRenderedSubtask(live, cached),
          fallbackTask,
        )!
      : { ...fallbackTask, steps: cached?.steps };
  const { models, tokenUsageEnabled } = useModels();
  const updateSubtask = useUpdateSubtask();
  const modelLabel = resolveSubtaskModelLabel(task.modelName, models);
  const tokenLabel = tokenUsageEnabled
    ? formatSubtaskTokenUsage(task.usage)
    : undefined;
  const runtimeUsageLabel = tokenUsageEnabled
    ? tokenLabel
      ? `${tokenLabel} ${t.tokenUsage.label}`
      : task.status === "in_progress"
        ? t.tokenUsage.collecting
        : t.tokenUsage.unavailableShort
    : undefined;

  // The card shows the subagent's step timeline (#3779): its reasoning turns
  // (AI text) interleaved with the tools it ran (by name). See stepsForDisplay
  // for what is kept/dropped.
  const displaySteps = stepsForDisplay(task.steps, task.status);

  // Only an actual result confirms that a partial read can be refreshed.
  const finalRead =
    !allowLegacyLive &&
    !!resultMessage &&
    isTerminalSubtaskStatus(fallbackTask.status);
  const stepsCount = task.steps?.length ?? 0;
  const canFetch =
    !!threadId && !!runId && (!!dispatchMessageId || allowLegacySteps);
  const showUnavailable =
    !stepsCount &&
    (canFetch ? unavailableRun === runId : !!threadId && !!resultMessage);
  // Rejoining can deliver a later step before the first expansion.
  const missingSteps = (task.steps?.at(-1)?.message_index ?? 0) > stepsCount;
  const backfillRef = useRef<ReturnType<typeof fetchSubtaskSteps> | null>(null);
  useEffect(
    () => () => {
      backfillRef.current = null;
    },
    [threadId, runId, taskKey, finalRead, dispatchMessageId, allowLegacySteps],
  );

  useEffect(() => {
    if (
      collapsed ||
      backfillRef.current ||
      (stepsCount > 0 && !missingSteps && !finalRead)
    ) {
      return;
    }
    if (!canFetch) {
      return;
    }
    const request = fetchSubtaskSteps(threadId, runId, taskId, {
      dispatchMessageId,
      allowLegacy: allowLegacySteps,
    });
    backfillRef.current = request;
    request
      .then((steps) => {
        if (backfillRef.current !== request) return;
        if (steps.length > 0) {
          updateSubtask(
            { id: taskKey, steps, stepsRunId: runId },
            { stepSource: "history" },
          );
        } else {
          setUnavailableRun(runId);
        }
      })
      .catch(() => {
        // Allow a retry on the next expand if the fetch failed.
        if (backfillRef.current === request) {
          backfillRef.current = null;
          setUnavailableRun(runId);
        }
      });
  }, [
    collapsed,
    canFetch,
    stepsCount,
    missingSteps,
    finalRead,
    threadId,
    runId,
    taskId,
    dispatchMessageId,
    allowLegacySteps,
    taskKey,
    updateSubtask,
  ]);
  const icon = useMemo(() => {
    if (task.status === "completed") {
      return <CheckCircleIcon className="size-3" />;
    } else if (task.status === "failed") {
      return <XCircleIcon className="size-3 text-red-500" />;
    } else if (task.status === "in_progress") {
      return <Loader2Icon className="size-3 animate-spin" />;
    }
  }, [task.status]);
  return (
    <ChainOfThought
      className={cn("relative w-full gap-2 rounded-lg border py-0", className)}
      open={!collapsed}
    >
      <div
        className={cn(
          "ambilight z-[-1]",
          task.status === "in_progress" ? "enabled" : "",
        )}
      ></div>
      {task.status === "in_progress" && (
        <>
          <ShineBorder
            borderWidth={1.5}
            shineColor={["#A07CFE", "#FE8FB5", "#FFBE7B"]}
          />
        </>
      )}
      <div className="bg-background/95 flex w-full flex-col rounded-lg">
        <div className="flex w-full items-center justify-between p-0.5">
          <Button
            className="w-full items-start justify-start text-left"
            variant="ghost"
            onClick={() => setCollapsed(!collapsed)}
          >
            <div className="flex w-full items-center justify-between">
              <ChainOfThoughtStep
                className="min-w-24 flex-1 font-normal"
                label={
                  <span className="block truncate" title={task.description}>
                    {task.status === "in_progress" ? (
                      <Shimmer
                        as="span"
                        className="inline"
                        duration={3}
                        spread={3}
                      >
                        {task.description}
                      </Shimmer>
                    ) : (
                      task.description
                    )}
                  </span>
                }
                icon={<ClipboardListIcon />}
              ></ChainOfThoughtStep>
              <div className="flex min-w-0 items-center gap-1">
                {collapsed && (
                  <div
                    className={cn(
                      "text-muted-foreground flex min-w-0 items-center gap-1 text-xs font-normal",
                      task.status === "failed" ? "text-red-500 opacity-67" : "",
                    )}
                  >
                    {modelLabel && (
                      <span className="max-w-32 truncate" title={modelLabel}>
                        {modelLabel}
                      </span>
                    )}
                    {runtimeUsageLabel && (
                      <span
                        className="max-w-28 truncate"
                        title={runtimeUsageLabel}
                      >
                        {runtimeUsageLabel}
                      </span>
                    )}
                    {icon}
                    <FlipDisplay
                      className="max-w-[420px] truncate pb-1"
                      uniqueKey={task.latestMessage?.id ?? ""}
                    >
                      {task.status === "in_progress" &&
                      task.latestMessage &&
                      hasToolCalls(task.latestMessage)
                        ? explainLastToolCall(task.latestMessage, t)
                        : t.subtasks[task.status]}
                    </FlipDisplay>
                  </div>
                )}
                <ChevronUp
                  className={cn(
                    "text-muted-foreground size-4",
                    !collapsed ? "" : "rotate-180",
                  )}
                />
              </div>
            </div>
          </Button>
        </div>
        <ChainOfThoughtContent className="px-4 pb-4">
          {task.prompt && (
            <ChainOfThoughtStep
              label={
                <SafeStreamdown
                  {...streamdownPluginsWithoutRawHtml}
                  animated={streamdownWordAnimation}
                  components={toStreamdownComponents({ a: CitationLink })}
                  isAnimating={isLoading}
                >
                  {task.prompt}
                </SafeStreamdown>
              }
            ></ChainOfThoughtStep>
          )}
          {showUnavailable && (
            <ChainOfThoughtStep label={t.subtasks.stepsUnavailable} />
          )}
          {displaySteps.map((step, i) => {
            const isLastWhileRunning =
              task.status === "in_progress" && i === displaySteps.length - 1;
            const icon = isLastWhileRunning ? (
              <Loader2Icon className="size-4 animate-spin" />
            ) : step.kind === "tool" ? (
              <WrenchIcon className="size-4" />
            ) : (
              <SparklesIcon className="size-4" />
            );
            return (
              <ChainOfThoughtStep
                key={`${step.message_index}-${i}`}
                label={
                  step.kind === "tool" ? (
                    (step.tool_name ?? t.subtasks[task.status])
                  ) : (
                    <div className="text-muted-foreground line-clamp-3 text-sm">
                      <MarkdownContent
                        content={step.text}
                        isLoading={false}
                        components={reportComponents}
                      />
                    </div>
                  )
                }
                icon={icon}
              />
            );
          })}
          {task.status === "completed" && (
            <>
              <ChainOfThoughtStep
                label={t.subtasks.completed}
                icon={<CheckCircleIcon className="size-4" />}
              ></ChainOfThoughtStep>
              <ChainOfThoughtStep
                label={
                  task.result ? (
                    <MarkdownContent
                      // Streamdown caches blocks by text. Re-resolve unchanged
                      // report text when its validated evidence arrives/changes.
                      key={reportSources.map((source) => source.id).join(",")}
                      content={task.result}
                      isLoading={false}
                      components={reportComponents}
                    />
                  ) : null
                }
              ></ChainOfThoughtStep>
            </>
          )}
          {task.status === "failed" && (
            <ChainOfThoughtStep
              label={<div className="text-red-500">{task.error}</div>}
              icon={<XCircleIcon className="size-4 text-red-500" />}
            ></ChainOfThoughtStep>
          )}
        </ChainOfThoughtContent>
      </div>
    </ChainOfThought>
  );
}
