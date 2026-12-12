import type { AIMessage } from "@langchain/langgraph-sdk";

type ToolCall = NonNullable<AIMessage["tool_calls"]>[number];

function parseJSON(value: unknown): unknown {
  if (typeof value !== "string") return value;
  try {
    return JSON.parse(value) as unknown;
  } catch {
    return undefined;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isToolCallList(calls: unknown[]): calls is ToolCall[] {
  for (const call of calls) {
    if (
      !isRecord(call) ||
      typeof call.name !== "string" ||
      !call.name.trim() ||
      !isRecord(call.args) ||
      (call.id !== undefined && typeof call.id !== "string") ||
      (call.type !== undefined && call.type !== "tool_call")
    ) {
      return false;
    }
  }
  return true;
}

/**
 * A display-only view of tool calls from live or persisted messages.
 * Accept complete JSON encodings, never repair partial/malformed JSON. Keep a
 * named call with empty args when its arguments are unavailable, so its result
 * can still be associated by ID. The original message is left untouched.
 */
export function getToolCalls(message: {
  type?: unknown;
  tool_calls?: unknown;
}): ToolCall[] {
  if (message.type !== "ai") return [];
  const calls = parseJSON(message.tool_calls);
  if (!Array.isArray(calls)) return [];

  // Keep SDK arrays and provider metadata intact on the common path.
  if (isToolCallList(calls)) return calls;

  const normalized: ToolCall[] = [];
  for (const call of calls as unknown[]) {
    if (
      !isRecord(call) ||
      typeof call.name !== "string" ||
      !call.name.trim() ||
      (call.id != null && typeof call.id !== "string")
    ) {
      continue;
    }
    const args = parseJSON(call.args);
    normalized.push({
      name: call.name,
      args: isRecord(args) ? args : {},
      ...(typeof call.id === "string" ? { id: call.id } : {}),
      ...(call.type === "tool_call" ? { type: "tool_call" as const } : {}),
    });
  }
  return normalized;
}
