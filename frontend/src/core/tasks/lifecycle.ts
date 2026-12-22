import type { AIMessage } from "@langchain/langgraph-sdk";

import { normalizeTokenUsage } from "../messages/usage";

import { messageToStep } from "./steps";
import type { Subtask } from "./types";

// Live progress is separate from the message-derived card and its REST cache.
export function liveSubtaskKey(taskId: string, dispatchMessageId?: string) {
  return JSON.stringify(["live", dispatchMessageId, taskId]);
}

/** Convert an additive task lifecycle event into a task-state update. */
export function taskEventToSubtaskUpdate(
  event: unknown,
): (Partial<Subtask> & { id: string }) | null {
  if (
    !isRecord(event) ||
    (event.type !== "task_started" && event.type !== "task_running")
  ) {
    return null;
  }

  const taskId = event.task_id;
  if (typeof taskId !== "string" || !taskId.trim()) {
    return null;
  }

  const dispatch = event.dispatch_message_id;
  if (dispatch !== undefined && (typeof dispatch !== "string" || !dispatch))
    return null;
  const id = liveSubtaskKey(taskId, dispatch);
  const modelName = normalizeModelName(event.model_name);
  const update: Partial<Subtask> & { id: string } = { id };
  if (modelName) update.modelName = modelName;
  if (event.type === "task_running") {
    const usage = normalizeTokenUsage(event.usage);
    if (usage) update.usage = usage;
    if (isRecord(event.message)) {
      update.latestMessage = event.message as AIMessage;
      update.steps = [
        messageToStep(
          event.message,
          typeof event.message_index === "number" ? event.message_index : 0,
        ),
      ];
    }
    if (!usage && !modelName && !update.steps) return null;
  }
  return update;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function normalizeModelName(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() ? value.trim() : undefined;
}
