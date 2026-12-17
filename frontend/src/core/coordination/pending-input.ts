import type { Message } from "@langchain/langgraph-sdk";

import { hasOpenHumanInputRequest } from "@/core/messages/human-input";
import { isHiddenFromUIMessage } from "@/core/messages/utils";

import type { PendingInput, TaskSummary } from "./types";

export function formatWorkerInterruptPrompt(input?: PendingInput | null) {
  if (input?.kind !== "interrupt") return undefined;
  const prompt = input.prompt?.trim();
  if (prompt) return prompt;
  if (typeof input.raw_value === "string") {
    return input.raw_value.trim() || undefined;
  }
  if (input.raw_value == null) return undefined;
  return JSON.stringify(input.raw_value, null, 2);
}

export function workerPauseKey(
  taskId: string,
  execution: TaskSummary["execution"],
) {
  const pendingInput = execution?.pending_input;
  return JSON.stringify([
    taskId,
    execution?.id,
    pendingInput?.kind ?? execution?.pause_kind,
    pendingInput?.interrupt_id,
    pendingInput?.request?.request_id,
  ]);
}

export function workerReplyState(
  item: TaskSummary | undefined,
  messages: Message[],
) {
  const execution = item?.execution;
  if (!item?.waiting_for_input || !execution?.id) {
    return { activeRequestId: undefined, needsReply: false };
  }
  const input = execution.pending_input;
  const requestId =
    input?.kind === "clarification" ? input.request?.request_id : undefined;
  const activeRequestId =
    requestId &&
    hasOpenHumanInputRequest(
      messages,
      (message) => !isHiddenFromUIMessage(message),
      requestId,
    )
      ? requestId
      : undefined;
  const needsReply =
    !activeRequestId &&
    (input?.kind === "interrupt" ||
      input?.kind === "clarification" ||
      (!input && execution.pause_kind === "clarification"));
  return { activeRequestId, needsReply };
}
