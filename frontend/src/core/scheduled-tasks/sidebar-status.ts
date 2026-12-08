import type { ThreadExecutionStatus } from "@/core/threads/types";

import { isTaskBusy, type ScheduledTask } from "./types";

type ScheduleState =
  | "scheduled"
  | "running"
  | "completed"
  | "failed"
  | "unmet"
  | "stopped";

export type SidebarStatus = ThreadExecutionStatus | ScheduleState;

export function isSidebarResult(
  state: SidebarStatus | null | undefined,
): state is "completed" | "failed" | "unmet" {
  return state === "completed" || state === "failed" || state === "unmet";
}

type Marker = {
  state: ScheduleState;
  changedAt: number;
  id: string;
  revision: string;
};

export type UnattachedSidebarTask = {
  id: string;
  title: string;
  state: Exclude<ScheduleState, "stopped">;
};

function takesPriority(marker: Marker, previous: Marker) {
  if ((marker.state === "running") !== (previous.state === "running"))
    return marker.state === "running";
  return marker.changedAt === previous.changedAt
    ? marker.id > previous.id
    : marker.changedAt > previous.changedAt;
}

function scheduleState(task: ScheduledTask): ScheduleState | null {
  if (isTaskBusy(task)) return "running";
  if (task.active_run_status === "queued") return "scheduled";
  if (task.status === "cancelled" || task.status === "paused") return null;
  // An unmet one-time occurrence also marks its parent task as failed.
  if (task.latest_occurrence_status === "unmet") return "unmet";
  if (task.status === "failed") return "failed";
  switch (task.latest_occurrence_status) {
    case "success":
      return "completed";
    case "failed":
      return "failed";
    case "interrupted":
      return "stopped";
    case "running":
    case "launching":
      return "running";
    case "queued":
      return "scheduled";
  }
  if (task.status === "completed") return "completed";
  // Do not infer success from a counter on older gateways.
  return task.status === "enabled" &&
    task.next_run_at &&
    (!task.run_count || task.latest_occurrence_status === "skipped")
    ? "scheduled"
    : null;
}

export function indexSidebarSchedules(tasks: readonly ScheduledTask[]) {
  const byThread = new Map<string, Marker>();
  const unattached: UnattachedSidebarTask[] = [];
  for (const task of tasks) {
    const state = scheduleState(task);
    if (!state) continue;
    // Finished results follow the occurrence, not edits to the parent task.
    const timestamp =
      state === "scheduled" || state === "running"
        ? task.updated_at
        : task.latest_occurrence_created_at;
    const changedAt = Date.parse(timestamp ?? "");
    const marker = {
      state,
      changedAt: Number.isFinite(changedAt)
        ? changedAt
        : Number.NEGATIVE_INFINITY,
      id: task.id,
      // Task edits should not revive a dismissed occurrence result.
      revision: `schedule:${task.id}:${task.last_run_id ?? task.last_run_at ?? task.latest_occurrence_created_at ?? task.updated_at}`,
    };
    const targets = [
      task.origin_thread_id,
      task.context_mode === "reuse_thread" ? task.thread_id : null,
    ];
    if (!targets.some(Boolean) && !task.last_thread_id && state !== "stopped") {
      unattached.push({ id: task.id, title: task.title, state });
    }
    for (const threadId of targets) {
      if (!threadId) continue;
      const prev = byThread.get(threadId);
      if (!prev || takesPriority(marker, prev)) {
        byThread.set(threadId, marker);
      }
    }
  }
  return { byThread, unattached };
}

export function resolveSidebarStatus(
  run: ThreadExecutionStatus | null | undefined,
  marker: Marker | undefined,
  runCreatedAt?: string | null,
) {
  const chat = { state: run, revision: runCreatedAt ?? null };
  if (!marker || run === "running" || run === "queued" || run === "waiting")
    return chat;
  const admitted = runCreatedAt ? Date.parse(runCreatedAt) : NaN;
  if (
    run &&
    (admitted > marker.changedAt ||
      (!Number.isFinite(admitted) && (run === "failed" || run === "stopped")))
  )
    return chat;
  return marker;
}
