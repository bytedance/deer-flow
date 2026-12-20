import type { Message } from "@langchain/langgraph-sdk";

import { getMessageRunId } from "@/core/messages/run-duration";
import { getToolCalls } from "@/core/messages/tool-calls";

import { extractTextFromMessage, type MessageGroup } from "../messages/utils";
import {
  isUnmarkedTaskInput,
  taskRunId,
  trustedMessageSeq,
} from "../threads/message-order";

import { resolveSubtaskDescription } from "./presentation";
import { mergeSteps } from "./steps";
import {
  derivePendingSubtaskStatus,
  parseSubtaskResult,
} from "./subtask-result";
import { isTerminalSubtaskStatus } from "./subtask-update";
import type { Subtask } from "./types";

// A provider may restart call numbering on every model turn, even within a run.
export function getSubtaskKey(
  messageId: string | undefined,
  groupId: string | undefined,
  groupIndex: number,
  taskId: string,
) {
  const dispatchId = messageId ?? groupId ?? groupIndex;
  return JSON.stringify([dispatchId, taskId]);
}

interface SubtaskCardData {
  task: Subtask;
  resultMessage?: Message;
  awaitingHistory?: boolean;
}

export interface RenderedSubtasks {
  canUseLive: (taskId: string) => boolean;
  backfillRunId: (
    runId: string | undefined,
    taskId: string,
  ) => string | undefined;
  byGroup: Map<number, Map<string, SubtaskCardData>>;
  updates: Subtask[];
}

export function resolveRenderedSubtask(
  liveTask: Subtask | undefined,
  fallbackTask: Subtask | undefined,
): Subtask | undefined {
  if (!fallbackTask) {
    return liveTask;
  }

  if (!liveTask) {
    return fallbackTask;
  }

  const steps =
    liveTask.steps && fallbackTask.steps
      ? mergeSteps(fallbackTask.steps, liveTask.steps)
      : (liveTask.steps ?? fallbackTask.steps);
  if (!isTerminalSubtaskStatus(fallbackTask.status)) {
    return {
      ...fallbackTask,
      ...liveTask,
      steps,
      subagent_type: fallbackTask.subagent_type ?? liveTask.subagent_type,
      description: fallbackTask.description ?? liveTask.description,
      prompt: fallbackTask.prompt ?? liveTask.prompt,
      status: liveTask.status ?? fallbackTask.status,
    };
  }

  return {
    ...liveTask,
    ...fallbackTask,
    steps,
    latestMessage: liveTask.latestMessage ?? fallbackTask.latestMessage,
  };
}

export function collectRenderedSubtasks(
  groups: MessageGroup[],
  {
    isLoading,
    activeRunId,
    hasMoreHistory,
  }: { isLoading: boolean; activeRunId?: string; hasMoreHistory?: boolean },
  failedLabel: string,
  subtaskLabel: string,
): RenderedSubtasks {
  const byGroup: RenderedSubtasks["byGroup"] = new Map();
  // SSE only identifies the call. Persisted steps also identify the run.
  const liveCounts = new Map<string, number>();
  const historyCounts = new Map<string, number>();
  const updates: Subtask[] = [];

  for (const [groupIndex, group] of groups.entries()) {
    if (group.type !== "assistant:subagent") {
      continue;
    }

    const dispatch = group.messages[0];
    if (!dispatch) continue;
    const input = groups[groupIndex + 1]?.messages[0];
    const steer =
      input?.type === "human" && input.additional_kwargs?.run_input_id
        ? input
        : undefined;
    // Approval may split dispatch and execution across runs. A pending
    // slot identifies the executing run for that call only, not its siblings.
    const pendingRuns = new Map<string, string>();
    for (const slot of group.messages) {
      if (
        slot.type !== "tool" ||
        slot.additional_kwargs?.subagent_pending !== true ||
        (slot.name && slot.name !== "task")
      )
        continue;
      const run = taskRunId(slot);
      if (run) pendingRuns.set(slot.tool_call_id, run);
    }
    const fallbackRun = taskRunId(dispatch) ?? (steer && taskRunId(steer));
    const groupIsCurrent =
      groupIndex === groups.length - 1 ||
      (group.messages.length === 1 &&
        isUnmarkedTaskInput(
          activeRunId,
          groups[groupIndex - 1]?.messages.at(-1),
          dispatch,
          input,
        ));

    // getMessageGroups opens a separate group for every task dispatch.
    const calls = new Map<string, SubtaskCardData>();
    byGroup.set(groupIndex, calls);

    for (const message of group.messages) {
      if (message.type === "ai") {
        const runId = getMessageRunId(message);
        for (const toolCall of getToolCalls(message)) {
          if (toolCall.name !== "task" || !toolCall.id) {
            continue;
          }
          const taskId = toolCall.id;
          const key = getSubtaskKey(message.id, group.id, groupIndex, taskId);
          liveCounts.set(taskId, (liveCounts.get(taskId) ?? 0) + 1);
          const historyKey = JSON.stringify([runId, taskId]);
          historyCounts.set(
            historyKey,
            (historyCounts.get(historyKey) ?? 0) + 1,
          );
          const owner = pendingRuns.get(taskId) ?? fallbackRun;
          const status = derivePendingSubtaskStatus(
            taskId,
            group.messages,
            isLoading &&
              (groupIsCurrent || (!!activeRunId && owner === activeRunId)),
          );
          // Persisted or mid-stream calls can arrive without an args object.
          const args = (toolCall.args ?? {}) as Record<string, unknown>;
          const task: Subtask = {
            id: key,
            subagent_type: args.subagent_type as string,
            description: resolveSubtaskDescription(
              args.description,
              args.prompt,
              subtaskLabel,
            ),
            prompt: args.prompt as string,
            status,
            ...(status === "failed" ? { error: failedLabel } : {}),
          };
          calls.set(taskId, { task });
        }
        continue;
      }

      if (
        message.type !== "tool" ||
        (message.name && message.name !== "task") ||
        message.additional_kwargs?.subagent_pending === true
      )
        continue;
      const card = calls.get(message.tool_call_id);
      if (!card) continue;
      card.resultMessage = message;
      card.task = {
        ...card.task,
        ...parseSubtaskResult(
          extractTextFromMessage(message),
          message.additional_kwargs,
        ),
      };
    }

    // A missing result may still be on an older page. Only publish a
    // failure if the tool itself reported it.
    const partialHistory =
      hasMoreHistory &&
      (!!steer ||
        (trustedMessageSeq(dispatch) === undefined &&
          Array.from(calls.values()).some(
            ({ resultMessage }) =>
              resultMessage && trustedMessageSeq(resultMessage) !== undefined,
          )));
    for (const card of calls.values()) {
      if (card.resultMessage || card.task.status !== "failed") {
        updates.push(card.task);
      } else if (partialHistory) {
        card.awaitingHistory = true;
      }
    }
  }

  return {
    byGroup,
    updates,
    canUseLive: (taskId) => liveCounts.get(taskId) === 1,
    backfillRunId: (runId, taskId) =>
      !historyCounts.has(JSON.stringify([null, taskId])) &&
      historyCounts.get(JSON.stringify([runId, taskId])) === 1
        ? runId
        : undefined,
  };
}
