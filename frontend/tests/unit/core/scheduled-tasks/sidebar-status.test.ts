import { describe, expect, it } from "@rstest/core";

import {
  indexSidebarSchedules,
  resolveSidebarStatus,
} from "@/core/scheduled-tasks/sidebar-status";
import type { ScheduledTask } from "@/core/scheduled-tasks/types";

const task = (overrides: Partial<ScheduledTask> = {}): ScheduledTask => ({
  id: "reminder",
  title: "Send an update",
  origin_thread_id: "creator",
  thread_id: null,
  context_mode: "fresh_thread_per_run",
  assistant_id: null,
  prompt: "Update",
  schedule_type: "interval",
  schedule_spec: {},
  timezone: "UTC",
  status: "enabled",
  next_run_at: "2027-01-03T10:00:00Z",
  run_count: 0,
  last_error: null,
  last_run_id: null,
  last_thread_id: null,
  last_run_at: null,
  created_at: "2027-01-01T10:00:00Z",
  updated_at: "2027-01-01T10:00:00Z",
  ...overrides,
});

const status = (task: ScheduledTask, id = "creator") =>
  resolveSidebarStatus(
    "completed",
    indexSidebarSchedules([task]).byThread.get(id),
  ).state;

describe("sidebar schedule markers", () => {
  it("replaces the setup reply's blue dot with a clock, then a spinner, then the result of the occurrence", () => {
    expect(status(task())).toBe("scheduled");
    expect(status(task({ active_run_status: "queued" }))).toBe("scheduled");
    expect(status(task({ active_run_status: "running" }))).toBe("running");
    expect(
      status(task({ latest_occurrence_status: "success", run_count: 1 })),
    ).toBe("completed");
    expect(
      status(task({ latest_occurrence_status: "failed", run_count: 1 })),
    ).toBe("failed");
    expect(
      status(task({ latest_occurrence_status: "unmet", run_count: 1 })),
    ).toBe("failed");
    expect(
      status(task({ latest_occurrence_status: "interrupted", run_count: 1 })),
    ).toBe("stopped");
    expect(
      status(task({ status: "failed", latest_occurrence_status: null })),
    ).toBe("failed");
  });
  it("does not hide live, waiting, failed or manually stopped chat turns under a setup clock", () => {
    const marker = indexSidebarSchedules([task()]).byThread.get("creator");
    for (const state of [
      "queued",
      "running",
      "waiting",
      "failed",
      "stopped",
    ] as const)
      expect(resolveSidebarStatus(state, marker).state).toBe(state);
  });
  it("a later ordinary turn is not masked by an older schedule and a new schedule can replace an older failed turn", () => {
    const marker = indexSidebarSchedules([task()]).byThread.get("creator");
    expect(
      resolveSidebarStatus("completed", marker, "2027-01-02T10:00:00Z").state,
    ).toBe("completed");
    expect(
      resolveSidebarStatus("failed", marker, "2026-12-31T10:00:00Z").state,
    ).toBe("scheduled");
  });
  it("binds the setup marker to creator and reuse threads, never to past fresh run chats", () => {
    const { byThread, unattached } = indexSidebarSchedules([
      task({
        thread_id: "target",
        context_mode: "reuse_thread",
        last_thread_id: "old",
      }),
    ]);
    expect([...byThread.keys()].sort()).toEqual(["creator", "target"]);
    expect(unattached).toHaveLength(0);
  });
  it("exposes a task-page link only until there is a real thread; pause or cancel removes waiting clocks", () => {
    const unbound = task({ origin_thread_id: null });
    expect(
      indexSidebarSchedules([unbound]).unattached.map((x) => x.id),
    ).toEqual(["reminder"]);
    expect(
      indexSidebarSchedules([{ ...unbound, last_thread_id: "run" }]).unattached,
    ).toEqual([]);
    for (const state of ["paused", "cancelled"] as const) {
      const result = indexSidebarSchedules([
        task({ status: state }),
        { ...unbound, status: state },
      ]);
      expect(result.byThread.size).toBe(0);
      expect(result.unattached).toEqual([]);
    }
  });
  it("prefers an active occurrence; otherwise the newest task event wins, independent of API order", () => {
    const newer = task({
      id: "new",
      updated_at: "2027-01-02T10:00:00Z",
      latest_occurrence_status: "success",
    });
    const older = task();
    for (const rows of [
      [older, newer],
      [newer, older],
    ]) {
      expect(
        resolveSidebarStatus(
          null,
          indexSidebarSchedules(rows).byThread.get("creator"),
        ).state,
      ).toBe("completed");
      expect(
        resolveSidebarStatus(
          null,
          indexSidebarSchedules([
            ...rows,
            task({ id: "active", active_run_status: "running" }),
          ]).byThread.get("creator"),
        ).state,
      ).toBe("running");
    }
  });
});
