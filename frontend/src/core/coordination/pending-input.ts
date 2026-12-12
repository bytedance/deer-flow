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
    pendingInput?.interrupt_id ??
      pendingInput?.kind ??
      execution?.pause_kind ??
      "",
  ]);
}
