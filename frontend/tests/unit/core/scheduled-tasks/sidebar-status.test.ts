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
