import type { Message } from "@langchain/langgraph-sdk";

import { getMessageRunId } from "@/core/messages/run-duration";
import { getToolCalls } from "@/core/messages/tool-calls";

import { extractTextFromMessage, type MessageGroup } from "../messages/utils";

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

export interface RenderedSubtasks {
  canUseLive: (taskId: string) => boolean;
  backfillRunId: (
    runId: string | undefined,
    taskId: string,
  ) => string | undefined;
  tasks: Map<string, Subtask>;
  updates: Array<Partial<Subtask> & { id: string }>;
}

/** Only this group's matching result after the task invocation supplies evidence. */
export function findSubtaskResultMessage(
  group: MessageGroup,
  taskId: string,
): Message | undefined {
  if (group.type !== "assistant:subagent") return undefined;
  let invoked = false;
  for (const message of group.messages) {
    if (
      message.type === "ai" &&
      getToolCalls(message).some(
        (call) => call.name === "task" && call.id === taskId,
      )
    )
      invoked = true;
    if (
      invoked &&
      message.type === "tool" &&
      (!message.name || message.name === "task") &&
      message.additional_kwargs?.subagent_pending !== true &&
      message.tool_call_id === taskId
    )
      return message;
  }
  return undefined;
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
  isGroupLoading: (groupIndex: number) => boolean,
  failedLabel: string,
  subtaskLabel: string,
): RenderedSubtasks {
  const tasks = new Map<string, Subtask>();
  // SSE only identifies the call. Persisted steps also identify the run.
  const liveCounts = new Map<string, number>();
  const historyCounts = new Map<string, number>();
  const updates: Array<Partial<Subtask> & { id: string }> = [];

  for (const [groupIndex, group] of groups.entries()) {
    if (group.type !== "assistant:subagent") {
      continue;
    }

    const groupIsLoading = isGroupLoading(groupIndex);
    // getMessageGroups opens a separate group for every task dispatch.
    const calls = new Map<string, string>();

    for (const message of group.messages) {
      if (message.type === "ai") {
        const runId = getMessageRunId(message);
        for (const toolCall of getToolCalls(message)) {
          if (toolCall.name !== "task" || !toolCall.id) {
            continue;
          }
          const taskId = toolCall.id;
          const key = getSubtaskKey(message.id, group.id, groupIndex, taskId);
          calls.set(taskId, key);
          liveCounts.set(taskId, (liveCounts.get(taskId) ?? 0) + 1);
          const historyKey = JSON.stringify([runId, taskId]);
          historyCounts.set(
            historyKey,
            (historyCounts.get(historyKey) ?? 0) + 1,
          );
          const status = derivePendingSubtaskStatus(
            toolCall.id,
            group.messages,
            groupIsLoading,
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
          tasks.set(key, task);
          updates.push(task);
        }
        continue;
      }

      if (message.type === "tool" && message.tool_call_id) {
        if (message.additional_kwargs?.subagent_pending === true) continue;
        const key = calls.get(message.tool_call_id);
        if (!key || (message.name && message.name !== "task")) continue;
        const update = {
          id: key,
          ...parseSubtaskResult(
            extractTextFromMessage(message),
            message.additional_kwargs,
          ),
        };
        tasks.set(key, { ...tasks.get(key)!, ...update });
        updates.push(update);
      }
    }
  }

  return {
    tasks,
    updates,
    canUseLive: (taskId) => liveCounts.get(taskId) === 1,
    backfillRunId: (runId, taskId) =>
      !historyCounts.has(JSON.stringify([null, taskId])) &&
      historyCounts.get(JSON.stringify([runId, taskId])) === 1
        ? runId
        : undefined,
  };
}
