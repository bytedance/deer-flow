import { describe, expect, it } from "@rstest/core";

import {
  indexSidebarSchedules,
  resolveSidebarStatus,
} from "@/core/scheduled-tasks/sidebar-status";
import type { ScheduledTask } from "@/core/scheduled-tasks/types";

import { makeScheduledTask } from "../../helpers/scheduled-fixtures";

const task = (overrides: Partial<ScheduledTask> = {}) =>
  makeScheduledTask({
    id: "reminder",
    origin_thread_id: "creator",
    updated_at: "2027-01-01T10:00:00Z",
    ...overrides,
  });

const markerFor = (tasks = [task()]) =>
  indexSidebarSchedules(tasks).byThread.get("creator");

describe("sidebar schedule markers", () => {
  it("replaces the setup reply's blue dot with a clock, then a spinner, then the result of the occurrence", () => {
    const cases = [
      [{}, "scheduled"],
      [{ active_run_status: "queued" }, "scheduled"],
      [{ active_run_status: "running" }, "running"],
      [{ latest_occurrence_status: "success", run_count: 1 }, "completed"],
      [{ latest_occurrence_status: "failed", run_count: 1 }, "failed"],
      [{ latest_occurrence_status: "unmet", run_count: 1 }, "unmet"],
      [{ latest_occurrence_status: "interrupted", run_count: 1 }, "stopped"],
      [{ status: "failed", latest_occurrence_status: null }, "failed"],
    ] as const;
    for (const [overrides, expected] of cases) {
      expect(
        resolveSidebarStatus("completed", markerFor([task(overrides)])).state,
      ).toBe(expected);
    }
  });
  it("keeps a one-time unmet occurrence distinct from its failed parent", () => {
    const once = task({
      schedule_type: "once",
      status: "failed",
      latest_occurrence_status: "unmet",
      run_count: 1,
    });
    expect(resolveSidebarStatus(null, markerFor([once])).state).toBe("unmet");
  });
  it("does not hide live, waiting, failed or manually stopped chat turns under a setup clock", () => {
    const marker = markerFor();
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
    const marker = markerFor();
    expect(
      resolveSidebarStatus("completed", marker, "2027-01-02T10:00:00Z").state,
    ).toBe("completed");
    expect(
      resolveSidebarStatus("failed", marker, "2026-12-31T10:00:00Z").state,
    ).toBe("scheduled");
  });
  it.each([
    ["success", "failed", "completed"],
    ["failed", "completed", "failed"],
  ] as const)(
    "does not let renaming a %s schedule override a newer %s chat",
    (occurrenceStatus, chatStatus, scheduleStatus) => {
      const chatTime = "2027-01-01T10:00:00Z";
      const before = task({
        latest_occurrence_status: occurrenceStatus,
        latest_occurrence_created_at: "2027-01-01T09:00:00Z",
        updated_at: "2027-01-01T09:05:00Z",
        run_count: 1,
      });
      const renamed = {
        ...before,
        title: "New title",
        updated_at: "2027-01-01T11:00:00Z",
      };
      for (const row of [before, renamed]) {
        expect(
          resolveSidebarStatus(chatStatus, markerFor([row]), chatTime).state,
        ).toBe(chatStatus);
      }
      expect(markerFor([renamed])?.revision).toBe(
        markerFor([before])?.revision,
      );
      const reran = {
        ...renamed,
        latest_occurrence_created_at: "2027-01-01T12:00:00Z",
      };
      expect(
        resolveSidebarStatus(chatStatus, markerFor([reran]), chatTime).state,
      ).toBe(scheduleStatus);
    },
  );
  it("does not treat a task edit as a result timestamp on older gateways", () => {
    const marker = markerFor([task({ latest_occurrence_status: "failed" })]);
    expect(
      resolveSidebarStatus("completed", marker, "2027-01-01T09:00:00Z").state,
    ).toBe("completed");
    expect(resolveSidebarStatus(null, marker).state).toBe("failed");
  });
  it("gives a queued occurrence that never launched its own revision", () => {
    const before = task({
      latest_occurrence_status: "failed",
      latest_occurrence_created_at: "2027-01-01T09:00:00Z",
      last_run_id: "launched-run-1",
      last_run_at: "2027-01-01T09:01:00Z",
      updated_at: "2027-01-01T09:02:00Z",
      run_count: 1,
    });
    const expired = {
      ...before,
      latest_occurrence_created_at: "2027-01-01T10:00:00Z",
      updated_at: "2027-01-01T10:02:00Z",
      last_error: "scheduled task queue wait timeout exceeded",
    };
    expect(markerFor([expired])?.run).toBeNull();
    expect(markerFor([expired])?.revision).not.toBe(
      markerFor([before])?.revision,
    );
    const renamed = { ...expired, title: "New title" };
    expect(markerFor([renamed])?.revision).toBe(
      markerFor([expired])?.revision,
    );
  });
  it("binds the setup marker to creator and reuse threads, never to past fresh run chats", () => {
    const { byThread } = indexSidebarSchedules([
      task({
        thread_id: "target",
        context_mode: "reuse_thread",
        last_thread_id: "old",
      }),
    ]);
    expect([...byThread.keys()].sort()).toEqual(["creator", "target"]);
  });
  it("indexes the next idle repeat only on the thread it will reuse", () => {
    const reuse = task({ context_mode: "reuse_thread", thread_id: "target" });
    expect([...indexSidebarSchedules([reuse]).nextRunThreads]).toEqual([
      "target",
    ]);
    for (const overrides of [
      { context_mode: "fresh_thread_per_run" },
      { schedule_type: "once" },
      { next_run_at: null },
      { status: "paused" },
      { active_run_status: "queued" },
    ] as const) {
      expect(
        indexSidebarSchedules([{ ...reuse, ...overrides }]).nextRunThreads.size,
      ).toBe(0);
    }
  });
  it("keeps the paused state but drops a cancelled schedule", () => {
    expect(markerFor([task({ status: "paused" })])?.state).toBe("paused");
    expect(markerFor([task({ status: "cancelled" })])).toBeUndefined();
  });
  it("prefers an active occurrence; otherwise the newest occurrence wins, independent of API order", () => {
    const newer = task({
      id: "new",
      latest_occurrence_status: "success",
      latest_occurrence_created_at: "2027-01-02T10:00:00Z",
      updated_at: "2027-01-02T11:00:00Z",
    });
    const older = task({
      latest_occurrence_status: "failed",
      latest_occurrence_created_at: "2027-01-01T10:00:00Z",
      updated_at: "2027-01-03T10:00:00Z",
    });
    const active = task({ id: "active", active_run_status: "running" });
    for (const rows of [
      [older, newer],
      [newer, older],
    ]) {
      expect(resolveSidebarStatus(null, markerFor(rows)).state).toBe(
        "completed",
      );
      expect(
        resolveSidebarStatus(null, markerFor([...rows, active])).state,
      ).toBe("running");
    }
  });
});
