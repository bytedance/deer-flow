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
  removeEditedWorkerReference,
  selectableWorkerReferences,
  selectEditedWorkerReference,
  startWorkerReferenceEdit,
  updateWorkerReferenceEdit,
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

  it("stores readable UTF-16 spans across all reference kinds and repeat worker mentions", () => {
    const text = [
      "🦌",
      referenceToken("skill", "s", "Skill"),
      referenceToken("worker", "first", "Build"),
      referenceToken("file", "f", "🧪.txt"),
      referenceToken("worker", "report", "Build report"),
      referenceToken("conversation", "c", "Chat"),
      referenceToken("worker", "second", "Build"),
      referenceToken("extension", "e", "📦 Plugin"),
      referenceToken("worker", "first", "Build"),
    ].join(" ");
    const readable =
      "🦌 @Skill @Build @🧪.txt @Build report @Chat @Build @📦 Plugin @Build";
    expect(readableReferences(text)).toBe(readable);
    const refs = workerReferenceMetadata(text).worker_references!;
    expect(
      refs.map(({ task_id, mention_spans }) => [task_id, mention_spans]),
    ).toEqual([
      [
        "first",
        [
          { start: 10, end: 16 },
          { start: 63, end: 69 },
        ],
      ],
      ["report", [{ start: 25, end: 38 }]],
      ["second", [{ start: 45, end: 51 }]],
    ]);
    for (const { title, mention_spans } of refs) {
      expect(
        mention_spans?.map(({ start, end }) => readable.slice(start, end)),
      ).toEqual(mention_spans?.map(() => `@${title}`));
    }
  });

  it("validates, bounds and sorts stored spans against the authored text", () => {
    const references = readWorkerReferences(
      {
        worker_references: [
          {
            task_id: "build",
            title: "Build",
            mention_spans: [
              { start: 8, end: 14 },
              { start: 0, end: 6 },
              { start: 0, end: 6 },
              { start: -1, end: 5 },
              { start: 0.5, end: 6.5 },
              { start: 15, end: 21 },
              { start: 7, end: 13 },
              { start: 3, end: 3 },
            ],
          },
        ],
      },
      "@Build, @Build",
    );
    expect(references[0]?.mentionSpans).toEqual([
      { start: 0, end: 6 },
      { start: 8, end: 14 },
    ]);
  });

  it("asks which legacy worker to keep when a same-title mention is deleted", () => {
    const refs = [
      { taskId: "first", title: "Build" },
      { taskId: "second", title: "Build" },
    ];
    const initial = startWorkerReferenceEdit(
      "Compare @Build with @Build",
      refs,
    );
    expect(initial.references).toEqual(refs);
    const edited = updateWorkerReferenceEdit(
      initial,
      "Compare with @Build",
      refs,
    );
    expect(edited.references).toEqual([]);
    expect(edited.ambiguous).toEqual(refs);
    expect(
      updateWorkerReferenceEdit(edited, "Compare workers", refs).ambiguous,
    ).toEqual([]);
  });

  it("restores an exact worker span when undo returns to an earlier draft", () => {
    const original = [
      {
        taskId: "build",
        title: "Build",
        mentionSpans: [{ start: 7, end: 13 }],
      },
    ];
    const initial = startWorkerReferenceEdit("Review @Build", original);
    const shifted = updateWorkerReferenceEdit(
      initial,
      "Please review @Build",
      original,
    );
    const deleted = updateWorkerReferenceEdit(
      shifted,
      "Please review",
      original,
    );
    expect(deleted.references).toEqual([]);
    const undone = updateWorkerReferenceEdit(
      deleted,
      "Please review @Build",
      original,
    );
    expect(undone.references).toEqual([
      { ...original[0], mentionSpans: [{ start: 14, end: 20 }] },
    ]);
    expect(
      updateWorkerReferenceEdit(undone, "Review @Build", original).references,
    ).toEqual(original);
  });

  it("filters a manually removed worker when undo restores an older selection", () => {
    const original = [
      {
        taskId: "build",
        title: "Build",
        mentionSpans: [{ start: 7, end: 13 }],
      },
    ];
    const initial = startWorkerReferenceEdit("Review @Build", original);
    const shifted = updateWorkerReferenceEdit(
      initial,
      "Please review @Build",
      original,
    );
    const removed = removeEditedWorkerReference(shifted, "build");
    const undone = updateWorkerReferenceEdit(
      removed,
      "Review @Build",
      original,
    );
    expect(undone.references).toEqual([]);
  });

  it("can restore the original selection after the user re-adds a removed worker in another draft", () => {
    const original = [
      {
        taskId: "build",
        title: "Build",
        mentionSpans: [{ start: 7, end: 13 }],
      },
    ];
    const initial = startWorkerReferenceEdit("Review @Build", original);
    const removed = removeEditedWorkerReference(initial, "build");
    const shifted = updateWorkerReferenceEdit(
      removed,
      "Please review @Build",
      original,
    );
    const { reference, span } = selectableWorkerReferences(
      shifted,
      original,
    )[0]!;
    const reselected = selectEditedWorkerReference(
      shifted,
      reference,
      span,
      original,
    );
    expect(
      updateWorkerReferenceEdit(reselected, "Review @Build", original)
        .references,
    ).toEqual(original);
  });

  it("bounds serialized spans to the edit prepare limit without losing the worker ID", () => {
    const text = Array.from({ length: 33 }, () =>
      referenceToken("worker", "build", "Build"),
    ).join(" ");
    const [worker] = workerReferenceMetadata(text).worker_references!;
    expect(worker?.task_id).toBe("build");
    expect(worker?.mention_spans).toHaveLength(32);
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
