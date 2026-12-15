import type { Message } from "@langchain/langgraph-sdk";

import { getToolCalls } from "@/core/messages/tool-calls";

import { extractTextFromMessage, type MessageGroup } from "../messages/utils";

import { resolveSubtaskDescription } from "./presentation";
import {
  derivePendingSubtaskStatus,
  parseSubtaskResult,
} from "./subtask-result";
import { isTerminalSubtaskStatus } from "./subtask-update";
import type { Subtask } from "./types";

export interface RenderedSubtasks {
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
      message.name === "task" &&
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

  if (!isTerminalSubtaskStatus(fallbackTask.status)) {
    return {
      ...fallbackTask,
      ...liveTask,
      subagent_type: fallbackTask.subagent_type ?? liveTask.subagent_type,
      description: fallbackTask.description ?? liveTask.description,
      prompt: fallbackTask.prompt ?? liveTask.prompt,
      status: liveTask.status ?? fallbackTask.status,
    };
  }

  return {
    ...liveTask,
    ...fallbackTask,
    steps: liveTask.steps ?? fallbackTask.steps,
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
  const updates: Array<Partial<Subtask> & { id: string }> = [];

  for (const [groupIndex, group] of groups.entries()) {
    if (group.type !== "assistant:subagent") {
      continue;
    }

    const groupIsLoading = isGroupLoading(groupIndex);

    for (const message of group.messages) {
      if (message.type === "ai") {
        for (const toolCall of getToolCalls(message)) {
          if (toolCall.name !== "task" || !toolCall.id) {
            continue;
          }
          const status = derivePendingSubtaskStatus(
            toolCall.id,
            group.messages,
            groupIsLoading,
          );
          // Persisted or mid-stream calls can arrive without an args object.
          const args = (toolCall.args ?? {}) as Record<string, unknown>;
          const task: Subtask = {
            id: toolCall.id,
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
          tasks.set(task.id, { ...(tasks.get(task.id) ?? {}), ...task });
          updates.push(task);
        }
        continue;
      }

      if (message.type === "tool" && message.tool_call_id) {
        if (message.additional_kwargs?.subagent_pending === true) continue;
        const update = {
          id: message.tool_call_id,
          ...parseSubtaskResult(
            extractTextFromMessage(message),
            message.additional_kwargs,
          ),
        };
        const existingTask = tasks.get(message.tool_call_id);
        if (existingTask) {
          tasks.set(message.tool_call_id, { ...existingTask, ...update });
        }
        updates.push(update);
      }
    }
  }

  return { tasks, updates };
}
