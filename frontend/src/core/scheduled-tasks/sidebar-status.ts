import type { ThreadExecutionStatus } from "@/core/threads/types";

import { describeTaskLastError } from "./goal-outcome";
import { hasActiveRun, isTaskBusy, type ScheduledTask } from "./types";

type ScheduleState =
  | "scheduled"
  | "paused"
  | "running"
  | "completed"
  | "failed"
  | "unmet"
  | "unchecked"
  | "stopped";

export type SidebarStatus = ThreadExecutionStatus | ScheduleState;

export function isSidebarResult(
  state: SidebarStatus | null | undefined,
): state is "completed" | "failed" | "unmet" | "unchecked" {
  return (
    state === "completed" ||
    state === "failed" ||
    state === "unmet" ||
    state === "unchecked"
  );
}

type Marker = {
  state: ScheduleState;
  changedAt: number;
  createdAt: string | null;
  id: string;
  revision: string;
  run: {
    id: string;
    separateThreadId: string | null;
    outcome: ScheduledTask["latest_occurrence_status"];
  } | null;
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
  if (task.status === "cancelled") return null;
  if (
    task.status === "paused" &&
    (task.latest_occurrence_status !== "unmet" ||
      describeTaskLastError(task.last_error)?.kind !== "autoPause")
  ) {
    return "paused";
  }
  // An unmet one-time occurrence also marks its parent task as failed.
  if (task.latest_occurrence_status === "unmet") {
    return task.latest_occurrence_goal_check_failed ? "unchecked" : "unmet";
  }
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
  const nextRunThreads = new Set<string>();
  for (const task of tasks) {
    // A repeat goes to the reuse target, not necessarily the creator's chat.
    if (
      task.context_mode === "reuse_thread" &&
      task.thread_id &&
      task.schedule_type !== "once" &&
      task.status === "enabled" &&
      task.next_run_at &&
      !hasActiveRun(task)
    ) {
      nextRunThreads.add(task.thread_id);
    }
    const state = scheduleState(task);
    if (!state) continue;
    // Finished results follow the occurrence, not edits to the parent task.
    const timestamp =
      state === "scheduled" || state === "running" || state === "paused"
        ? task.updated_at
        : task.latest_occurrence_created_at;
    const changedAt = Date.parse(timestamp ?? "");
    const createdAt = task.latest_occurrence_created_at ?? null;
    // A queue failure can leave last_run_id pointing at an older occurrence.
    const run =
      task.last_run_id &&
      Date.parse(task.last_run_at ?? "") >= Date.parse(createdAt ?? "")
        ? {
            id: task.last_run_id,
            separateThreadId:
              task.context_mode === "fresh_thread_per_run"
                ? task.last_thread_id
                : null,
            outcome: task.latest_occurrence_status,
          }
        : null;
    const marker = {
      state,
      changedAt: Number.isFinite(changedAt)
        ? changedAt
        : Number.NEGATIVE_INFINITY,
      createdAt,
      id: task.id,
      run,
      // Task edits should not revive a dismissed occurrence result. When the
      // last run belongs to an older occurrence, key the revision by the
      // occurrence itself instead of reusing that stale run id.
      revision: `schedule:${task.id}:${run?.id ?? task.latest_occurrence_created_at ?? task.last_run_at ?? task.updated_at}`,
    };
    const targets = [
      task.origin_thread_id,
      task.context_mode === "reuse_thread" ? task.thread_id : null,
    ];
    for (const threadId of targets) {
      if (!threadId) continue;
      const prev = byThread.get(threadId);
      if (!prev || takesPriority(marker, prev)) {
        byThread.set(threadId, marker);
      }
    }
  }
  return { byThread, nextRunThreads };
}

export function resolveSidebarStatus(
  run: ThreadExecutionStatus | null | undefined,
  marker: Marker | undefined,
  runCreatedAt?: string | null,
) {
  const createdAt = runCreatedAt ?? null;
  const chat = { state: run, revision: createdAt, createdAt };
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
