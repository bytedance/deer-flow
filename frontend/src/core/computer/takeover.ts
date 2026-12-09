import type { Message } from "@langchain/langgraph-sdk";

import {
  extractHumanInputRequest,
  type HumanInputOption,
  type HumanInputRequest,
} from "@/core/messages/human-input";

/** `human_input_request.source` emitted by `computer_request_takeover`. */
export const COMPUTER_TAKEOVER_SOURCE = "computer_takeover";

const COMPUTER_TOOL_PREFIX = "computer_";

export type ComputerTakeoverOptionId = "done" | "cancel";

export function isComputerTakeoverRequest(
  request: HumanInputRequest | null | undefined,
): request is HumanInputRequest {
  return request?.source === COMPUTER_TAKEOVER_SOURCE;
}

/** The backend-supplied option with this id, which carries the answer text. */
export function findComputerTakeoverOption(
  request: HumanInputRequest,
  id: ComputerTakeoverOptionId,
): HumanInputOption | undefined {
  return request.options?.find((option) => option.id === id);
}

/** Takeover requests carried by the tool messages of one message group. */
export function extractComputerTakeoverRequests(
  messages: readonly Message[],
): HumanInputRequest[] {
  const requests: HumanInputRequest[] = [];
  const seen = new Set<string>();
  for (const message of messages) {
    const request = extractHumanInputRequest(message);
    if (isComputerTakeoverRequest(request) && !seen.has(request.request_id)) {
      seen.add(request.request_id);
      requests.push(request);
    }
  }
  return requests;
}

/**
 * Count the Computer Use tool calls and results in a thread. The count changes
 * when the agent starts, uses or closes a session, so it doubles as the key
 * that refreshes the session status; zero means the thread never used one.
 */
export function countComputerToolActivity(messages: readonly Message[]) {
  let count = 0;
  for (const message of messages) {
    if (message.type === "ai") {
      for (const toolCall of message.tool_calls ?? []) {
        if (toolCall.name.startsWith(COMPUTER_TOOL_PREFIX)) {
          count += 1;
        }
      }
    } else if (
      message.type === "tool" &&
      typeof message.name === "string" &&
      message.name.startsWith(COMPUTER_TOOL_PREFIX)
    ) {
      count += 1;
    }
  }
  return count;
}

export function isComputerToolName(name: string) {
  return name.startsWith(COMPUTER_TOOL_PREFIX);
}
