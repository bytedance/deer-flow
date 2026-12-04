import { describe, expect, it } from "@rstest/core";

import {
  inlineReferences,
  readableReferences,
  referenceToken,
  workerReferenceMetadata,
} from "@/components/workspace/mentions/inline-references";
import {
  buildWorkerReferenceMetadata,
  readWorkerReferences,
  workerDisplayTitle,
} from "@/core/coordination/references";
import { type TaskSummary } from "@/core/coordination/types";

describe("worker references", () => {
  it("round trips Unicode and characters that delimit reference tokens", () => {
    const taskId = "任务🦌%()[]!' <system>";
    const title = "审查🦌%()[]!' <system>";
    const token = referenceToken("worker", taskId, title);
    expect(inlineReferences(token)).toEqual([
      { kind: "worker", id: taskId, label: title, start: 0, end: token.length },
    ]);
    expect(readableReferences(`Status of ${token}?`)).toBe(
      `Status of @${title}?`,
    );
    expect(inlineReferences("@[%zz](ref:worker:abc)")).toEqual([]);
    const truncated = ("x".repeat(119) + "🦌").slice(0, 120);
    expect(
      readableReferences(referenceToken("worker", taskId, truncated)),
    ).toBe(`@${"x".repeat(119)}�`);
  });

  it("uses the task summary for a missing label and enriches the worker thread", () => {
    const item: TaskSummary = {
      task: {
        id: "task",
        title: null,
        objective: "  Review\n  the draft   ",
        status: "succeeded",
        parent_thread_id: "parent",
        parent_run_id: null,
        updated_at: "2026-11-01T12:00:00Z",
        revision: 1,
      },
      assignment: {
        thread_id: "coord-worker-draft",
        assistant_id: "lead_agent",
      },
      execution: null,
      waiting_for_input: false,
      authorization_required: false,
    };
    expect(workerDisplayTitle(item, "Untitled")).toBe("Review the draft");
    expect(
      workerDisplayTitle(
        { ...item, task: { ...item.task, title: "   " } },
        "Untitled",
      ),
    ).toBe("Untitled");
    expect(
      workerDisplayTitle(
        { ...item, task: { ...item.task, title: "x".repeat(121) } },
        "Untitled",
      ),
    ).toBe("x".repeat(120));
    expect(
      workerDisplayTitle(
        { ...item, task: { ...item.task, title: `${"x".repeat(119)}🦌extra` } },
        "Untitled",
      ),
    ).toBe(`${"x".repeat(119)}🦌`);
    const text = [
      referenceToken("worker", "task", ""),
      referenceToken("worker", "task", "Duplicate label"),
      referenceToken("worker", "missing", ""),
      referenceToken("skill", "skill", "Skill"),
    ].join(" ");
    expect(workerReferenceMetadata(text, [item], "Untitled")).toEqual({
      worker_references: [
        {
          task_id: "task",
          title: "Review the draft",
          worker_thread_id: "coord-worker-draft",
        },
        { task_id: "missing", title: "Untitled" },
      ],
    });
    expect(workerReferenceMetadata("No workers")).toEqual({});
  });

  it("rejects invalid IDs and keeps the first eight distinct references in order", () => {
    const worker = (index: number) => ({
      taskId: `task-${index}`,
      title: `Worker ${index}`,
    });
    const references = [
      worker(3),
      worker(1),
      ...Array.from({ length: 10 }, (_, index) => worker(index)),
    ];
    const expected = [3, 1, 0, 2, 4, 5, 6, 7].map(worker);
    const payload = buildWorkerReferenceMetadata(references);
    const malformed = [
      null,
      ["task"],
      "task",
      { task_id: 3 },
      { task_id: "" },
      { task_id: "x".repeat(129) },
    ];
    expect(
      readWorkerReferences({
        worker_references: [
          ...malformed,
          ...payload,
          { task_id: "overflow", title: "Overflow" },
        ],
      }),
    ).toEqual(expected);
    expect(payload.map(({ task_id }) => task_id)).toEqual(
      expected.map(({ taskId }) => taskId),
    );
    expect(
      readWorkerReferences({
        worker_references: [
          { task_id: "legacy", title: null, worker_thread_id: 4 },
        ],
      }),
    ).toEqual([{ taskId: "legacy", title: "" }]);
    expect(
      readWorkerReferences({ worker_references: { task_id: "not-an-array" } }),
    ).toEqual([]);
    expect(readWorkerReferences(undefined)).toEqual([]);
  });
});
