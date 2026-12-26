import { describe, expect, it } from "@rstest/core";

import {
  completedSubagentBatchItems,
  isActiveSubagentBatch,
  summarizeBatchChecks,
  subagentBatchProgress,
  type SubagentBatch,
} from "@/core/subagent-batches/types";

const BATCH: SubagentBatch = {
  id: "batch-1",
  title: "Records",
  subagent_type: "general-purpose",
  status: "running",
  total_items: 10,
  max_live_items: 5,
  max_running_items: 2,
  max_attempts: 3,
  counts: {
    pending: 2,
    queued: 2,
    leased: 1,
    running: 1,
    succeeded: 2,
    failed: 1,
    cancelled: 1,
  },
  created_at: "2026-08-24T00:00:00Z",
  updated_at: "2026-08-24T00:01:00Z",
  completed_at: null,
};

describe("batch item acceptance checks", () => {
  it("counts only matching checks with explicit boolean outcomes", () => {
    expect(
      summarizeBatchChecks({
        acceptance_criteria: ["a", "b", "c", "d", "e", "f", "g", "h"],
        acceptance_verdict: {
          leaves: [
            { criterion: "a", checked: true, holds: true },
            { criterion: "b", checked: true, holds: false },
            { criterion: "c", checked: "true", holds: true },
            { criterion: "d", checked: true },
            { criterion: "other", checked: true, holds: true },
            { criterion: "f", checked: false, holds: true },
            null,
          ],
          all_hold: true,
        },
      }),
    ).toEqual({ passed: 1, failed: 1, unverified: 6 });
  });

  it("distinguishes no criteria from malformed verdicts", () => {
    expect(summarizeBatchChecks({ acceptance_criteria: [] })).toBe("none");
    expect(
      summarizeBatchChecks({
        acceptance_criteria: ["a"],
        acceptance_verdict: { leaves: "not an array" },
      }),
    ).toEqual({ passed: 0, failed: 0, unverified: 1 });
    expect(
      summarizeBatchChecks({
        acceptance_criteria: ["a"],
        acceptance_verdict: { leaves: [{}, {}] },
      }),
    ).toBe("unavailable");
  });
});

describe("subagent batch progress", () => {
  it("keeps unknown outcomes active without counting them as completed", () => {
    const batch: SubagentBatch = {
      ...BATCH,
      recovery_policy: "conservative",
      counts: { ...BATCH.counts, running: 0, outcome_unknown: 1 },
    };
    expect(isActiveSubagentBatch(batch)).toBe(true);
    expect(completedSubagentBatchItems(batch)).toBe(4);
    expect(subagentBatchProgress(batch)).toBe(40);
  });

  it("keeps a completed batch observable while its requested follow-up is pending", () => {
    expect(
      isActiveSubagentBatch({
        ...BATCH,
        status: "completed",
        continuation_status: "pending",
      }),
    ).toBe(true);
    expect(
      isActiveSubagentBatch({
        ...BATCH,
        status: "completed",
        continuation_status: "cancelled",
      }),
    ).toBe(false);
  });
  it("counts only terminal items as completed progress", () => {
    expect(completedSubagentBatchItems(BATCH)).toBe(4);
    expect(subagentBatchProgress(BATCH)).toBe(40);
  });

  it("returns bounded progress for malformed persisted totals or counts", () => {
    expect(subagentBatchProgress({ ...BATCH, total_items: 0 })).toBe(0);
    expect(
      subagentBatchProgress({
        ...BATCH,
        total_items: 1,
        counts: { ...BATCH.counts, succeeded: 10 },
      }),
    ).toBe(100);
  });

  it.each(["queued", "running", "paused"] as const)(
    "treats %s as active",
    (status) => expect(isActiveSubagentBatch({ ...BATCH, status })).toBe(true),
  );

  it.each(["completed", "failed", "cancelled"] as const)(
    "treats %s as terminal",
    (status) => expect(isActiveSubagentBatch({ ...BATCH, status })).toBe(false),
  );
});
