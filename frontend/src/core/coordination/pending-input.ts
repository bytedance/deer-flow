import type { Message } from "@langchain/langgraph-sdk";

import {
  hasOpenHumanInputRequest,
  parseHitlApprovalRequest,
  type HitlApprovalRequest,
} from "@/core/messages/human-input";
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

export function workerApprovalState(
  execution: TaskSummary["execution"] | undefined,
  requests: readonly HitlApprovalRequest[] = [],
) {
  // A recovered task can still have the original checkpoint interrupt,
  // including decisions that can no longer be admitted. Its request ID can
  // also be in the set of already answered stream requests.
  const pending = execution?.pending_input;
  const recovered =
    execution?.status === "waiting_for_input" &&
    pending?.kind === "hitl_approval" &&
    pending.request?.allowed_decisions?.length === 1 &&
    pending.request.allowed_decisions[0] === "reject"
      ? parseHitlApprovalRequest(pending.request)
      : null;
  if (!recovered || !execution || recovered.transport === "live")
    return { approvalRequests: requests };
  return {
    approvalRequests: [
      recovered,
      ...requests.filter((request) => request.transport === "live"),
    ],
    approvalExecutionId: execution.id,
  };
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
