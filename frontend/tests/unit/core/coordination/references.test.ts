import { describe, expect, it } from "@rstest/core";

import {
  inlineReferences,
  readableReferences,
  referenceToken,
  workerReferenceMetadata,
} from "@/components/workspace/mentions/inline-references";
import {
  buildWorkerReferenceMetadata,
  keepEditedWorkerMentionsAsText,
  readWorkerReferences,
  removeEditedWorkerReference,
  selectableWorkerReferences,
  selectEditedWorkerReference,
  startWorkerReferenceEdit,
  updateWorkerReferenceEdit,
  workerDisplayTitle,
} from "@/core/coordination/references";
import { type TaskSummary } from "@/core/coordination/types";
import {
  type ModelControlDecision,
  modelTaskInput,
} from "@/core/models/control";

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

  it.each([
    ["turn", "这次用 ds：", " "],
    ["conversation", "以后用 ds：", "  🚀 "],
    ["turn", "这次用 🚀ds：", "  🚀 "],
    ["task", "让 ds 处理", " "],
  ] as const)(
    "keeps same-title workers in their own clauses for %s (%s)",
    (scope, prefix, gap) => {
      const a = referenceToken("worker", "a", "日报");
      const b = referenceToken("worker", "b", "日报");
      const draft = `${prefix}${gap}取消 ${a} 并保留 ${b}  `;
      const original = readableReferences(draft);
      const metadata = workerReferenceMetadata(draft);
      const input = modelTaskInput(
        original,
        {
          status: "resolved",
          scope,
          query: "ds",
          model_name: "ds",
          candidates: [],
          task_offset: Array.from(prefix).length,
        },
        metadata,
      );
      const text =
        scope === "task" ? original : `${gap}取消 @日报 并保留 @日报`.trim();
      expect(input.text).toBe(text);
      const kwargs = { ...metadata, ...input.additionalKwargs };
      const workerAt = (task_id: string, start: number) => ({
        task_id,
        title: "日报",
        mention_spans: [{ start, end: start + 3 }],
      });
      expect(kwargs.worker_references).toEqual([
        workerAt("a", text.indexOf("@")),
        workerAt("b", text.lastIndexOf("@")),
      ]);
      expect(
        buildWorkerReferenceMetadata(readWorkerReferences(kwargs, original)),
      ).toEqual(metadata.worker_references);
    },
  );

  it("does not rebind a stripped worker to plain text during Edit & Rerun", () => {
    const prefix = `这次用 ${referenceToken("worker", "a", "ds")}模型：`;
    const draft = `${prefix}取消 @ds`;
    const original = readableReferences(draft);
    const metadata = workerReferenceMetadata(draft);
    const choice: ModelControlDecision = {
      status: "resolved",
      scope: "turn",
      query: "@ds",
      model_name: "ds",
      candidates: [],
      task_offset: readableReferences(prefix).length,
    };
    const input = modelTaskInput(original, choice, metadata);
    const kwargs = { ...metadata, ...input.additionalKwargs };
    const workers = readWorkerReferences(kwargs, original);
    const edit = startWorkerReferenceEdit(original, workers, kwargs);
    const updated = updateWorkerReferenceEdit(edit, original + "！", workers);
    expect(buildWorkerReferenceMetadata(updated.references)).toEqual([]);
    expect(kwargs.worker_references).toEqual([]);

    const legacy = { task_id: "legacy", title: "other" };
    const mixed = modelTaskInput(original, choice, {
      worker_references: [...(metadata.worker_references ?? []), legacy],
    });
    expect(mixed.additionalKwargs.worker_references).toEqual([legacy]);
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

  it("keeps repeated legacy labels unplaced until an occurrence is chosen", () => {
    const workers = [{ task_id: "w1", title: "Alice" }];
    const original = readWorkerReferences({ worker_references: workers });
    const initial = startWorkerReferenceEdit(
      "Ask @Alice and @Alice then notify @Alice",
      original,
    );
    const text = "Please ask @Alice and @Alice then notify @Alice";
    const edited = updateWorkerReferenceEdit(initial, text, original);
    expect(edited.ambiguous).toEqual([]);
    expect(buildWorkerReferenceMetadata(edited.references)).toEqual(workers);
    const removed = removeEditedWorkerReference(edited, "w1");
    const { reference, span } = selectableWorkerReferences(
      removed,
      original,
    )[2]!;
    const selected = selectEditedWorkerReference(
      removed,
      reference,
      span,
      original,
    );
    expect(buildWorkerReferenceMetadata(selected.references)).toEqual([
      {
        ...workers[0],
        mention_spans: [{ start: text.lastIndexOf("@"), end: text.length }],
      },
    ]);
    const deleted = updateWorkerReferenceEdit(edited, "Ask @Alice", original);
    expect(deleted.references).toEqual([]);
    expect(deleted.ambiguous).toEqual(original);
  });

  it("never offers a shorter legacy worker in place of a longer member label", () => {
    const original = [{ taskId: "w1", title: "Alice" }];
    const initial = startWorkerReferenceEdit(
      "Ask @Alice and @Alice Chen",
      original,
      {
        extension_mentions: [{ label: "Alice Chen" }],
      },
    );
    const edited = updateWorkerReferenceEdit(
      initial,
      "Notify @Alice Chen",
      original,
    );
    expect(edited.references).toEqual([]);
    expect(edited.ambiguous).toEqual([]);
    expect(selectableWorkerReferences(edited, original)).toEqual([]);
  });

  it("keeps a confirmed shorter worker selectable alongside a detached worker", () => {
    const text = "Ask @Alice Chen then @Alice Chen";
    const start = text.lastIndexOf("@");
    const original = [
      {
        taskId: "w1",
        title: "Alice",
        mentionSpans: [{ start, end: start + 6 }],
      },
      { taskId: "w2", title: "Review" },
    ];
    const initial = startWorkerReferenceEdit(text, original, {
      extension_mentions: [{ label: "Alice Chen" }],
    });
    const removed = removeEditedWorkerReference(initial, "w1");
    expect(selectableWorkerReferences(removed, original)).toContainEqual({
      reference: original[0],
      span: { start, end: start + 6 },
      occurrence: 2,
    });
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

  it.each(["", "🦌 "])(
    "relocates the lone worker inside a rewrite with prefix %j",
    (prefix) => {
      const refs = [
        {
          taskId: "build",
          title: "Build",
          mentionSpans: [{ start: prefix.length + 4, end: prefix.length + 10 }],
        },
      ];
      const initial = startWorkerReferenceEdit(
        `${prefix}Ask @Build to add tests`,
        refs,
      );
      const edited = updateWorkerReferenceEdit(
        initial,
        `${prefix}Please ask @Build to add unit tests`,
        refs,
      );
      expect(edited.references).toEqual([
        {
          ...refs[0],
          mentionSpans: [
            { start: prefix.length + 11, end: prefix.length + 17 },
          ],
        },
      ]);
      expect(edited.ambiguous).toEqual([]);
    },
  );

  it("rescans with the longest original title and respects a removed worker", () => {
    const original = [
      {
        taskId: "build",
        title: "Build",
        mentionSpans: [{ start: 8, end: 14 }],
      },
      {
        taskId: "report",
        title: "Build report",
        mentionSpans: [{ start: 20, end: 33 }],
      },
    ];
    const initial = startWorkerReferenceEdit(
      "Compare @Build with @Build report",
      original,
    );
    const text = "Please summarize @Build report today";
    expect(
      updateWorkerReferenceEdit(initial, text, original).references,
    ).toEqual([{ ...original[1], mentionSpans: [{ start: 17, end: 30 }] }]);
    const removed = removeEditedWorkerReference(initial, "report");
    const edited = updateWorkerReferenceEdit(removed, text, original);
    expect(edited.references).toEqual([]);
    expect(edited.ambiguous).toEqual([]);
  });

  it("keeps an anchored authored mention from being claimed by a longer title", () => {
    const original = [
      {
        taskId: "build",
        title: "Build",
        mentionSpans: [{ start: 4, end: 10 }],
      },
      {
        taskId: "report",
        title: "Build report",
        mentionSpans: [{ start: 28, end: 41 }],
      },
    ];
    const initial = startWorkerReferenceEdit(
      "Ask @Build report, then ask @Build report.",
      original,
    );
    const edited = updateWorkerReferenceEdit(
      initial,
      "Ask @Build report once",
      original,
    );
    expect(edited.references).toEqual([original[0]]);
    expect(edited.ambiguous).toEqual([]);
  });

  it.each([
    "@Builder",
    "@Build-123",
    "@Build_2",
    "reviewer@Build.example",
    "reviewer_@Build.example",
    "https://wiki.example/@Build",
  ])("does not relocate a worker inside %s", (word) => {
    const original = [
      {
        taskId: "build",
        title: "Build",
        mentionSpans: [{ start: 4, end: 10 }],
      },
    ];
    const initial = startWorkerReferenceEdit(
      "Ask @Build to add tests",
      original,
    );
    const edited = updateWorkerReferenceEdit(
      initial,
      `Please ask ${word} to add unit tests`,
      original,
    );
    expect(edited.references).toEqual([]);
    expect(edited.ambiguous).toEqual([]);
    expect(selectableWorkerReferences(edited, original)).toEqual([]);
  });

  it.each(["*", "_", "`"])(
    "relocates a worker wrapped in %s Markdown markers",
    (wrapper) => {
      const original = [{ taskId: "build", title: "Build" }];
      const initial = startWorkerReferenceEdit("Ask @Build", original);
      const edited = updateWorkerReferenceEdit(
        initial,
        `Review ${wrapper}@Build${wrapper} today.`,
        original,
      );
      expect(edited.references).toEqual([
        { ...original[0], mentionSpans: [{ start: 8, end: 14 }] },
      ]);
    },
  );

  it("preserves an authored worker adjacent to unedited text", () => {
    const original = [
      {
        taskId: "build",
        title: "Build",
        mentionSpans: [{ start: 3, end: 9 }],
      },
    ];
    const initial = startWorkerReferenceEdit("Ask@Build today", original);
    const edited = updateWorkerReferenceEdit(
      initial,
      "Ask@Build tomorrow",
      original,
    );
    expect(edited.references).toEqual(original);
    expect(edited.ambiguous).toEqual([]);
  });

  it("drops an authored worker when its adjacent text changes", () => {
    const original = [
      {
        taskId: "build",
        title: "Build",
        mentionSpans: [{ start: 3, end: 9 }],
      },
    ];
    const initial = startWorkerReferenceEdit("Ask@Build.example", original);
    const edited = updateWorkerReferenceEdit(
      initial,
      "reviewer@Build.example",
      original,
    );
    expect(edited.references).toEqual([]);
    expect(edited.ambiguous).toEqual([]);
  });

  it("requires reselection after deleting the selected occurrence and keeping a plain mention", () => {
    const original = [
      {
        taskId: "build",
        title: "Build",
        mentionSpans: [{ start: 23, end: 29 }],
      },
    ];
    const initial = startWorkerReferenceEdit(
      "Quote @Build, then ask @Build",
      original,
    );
    expect(initial.references).toEqual(original);
    const edited = updateWorkerReferenceEdit(initial, "Quote @Build", original);
    expect(edited.references).toEqual([]);
    expect(edited.ambiguous).toEqual([{ taskId: "build", title: "Build" }]);
  });

  it.each([
    [
      "Ask @Build to add tests",
      "Quote @Build, then ask @Build to add unit tests",
    ],
    ["Ask @Build to add tests, then quote @Build", "Quote @Build"],
  ])(
    "requires reselection when %j is rewritten to %j with a competing plain label",
    (before, after) => {
      const original = [
        {
          taskId: "build",
          title: "Build",
          mentionSpans: [{ start: 4, end: 10 }],
        },
      ];
      const initial = startWorkerReferenceEdit(before, original);
      const edited = updateWorkerReferenceEdit(initial, after, original);
      expect(edited.references).toEqual([]);
      expect(edited.ambiguous).toEqual([{ taskId: "build", title: "Build" }]);
    },
  );

  it("offers each unclaimed occurrence and binds only the chosen one", () => {
    const original = [
      {
        taskId: "build",
        title: "Build",
        mentionSpans: [{ start: 4, end: 10 }],
      },
    ];
    const edited = updateWorkerReferenceEdit(
      startWorkerReferenceEdit("Ask @Build to add tests", original),
      "Quote @Build, then ask @Build to add unit tests",
      original,
    );
    const options = selectableWorkerReferences(edited, original);
    expect(options).toEqual([
      { reference: original[0], span: { start: 6, end: 12 }, occurrence: 1 },
      { reference: original[0], span: { start: 23, end: 29 }, occurrence: 2 },
    ]);
    const { reference, span } = options[1]!;
    const selected = selectEditedWorkerReference(
      edited,
      reference,
      span,
      original,
    );
    expect(selected.ambiguous).toEqual([]);
    expect(selected.references).toEqual([
      { ...reference, mentionSpans: [{ start: 23, end: 29 }] },
    ]);
  });

  it("remembers a plain-text decision during undo and allows explicit reselection", () => {
    const original = [
      {
        taskId: "first",
        title: "Build",
        mentionSpans: [{ start: 8, end: 14 }],
      },
      {
        taskId: "second",
        title: "Build",
        mentionSpans: [{ start: 20, end: 26 }],
      },
    ];
    const originalText = "Compare @Build with @Build";
    const text = "Only summarize @Build";
    const initial = startWorkerReferenceEdit(originalText, original);
    const edited = updateWorkerReferenceEdit(initial, text, original);
    expect(edited.ambiguous.map((ref) => ref.taskId)).toEqual([
      "first",
      "second",
    ]);
    const plain = keepEditedWorkerMentionsAsText(edited);
    const longer = updateWorkerReferenceEdit(
      plain,
      "Only summarize @Build please",
      original,
    );
    const undone = updateWorkerReferenceEdit(longer, text, original);
    expect(undone.ambiguous).toEqual([]);
    expect(undone.references).toEqual([]);
    expect(
      updateWorkerReferenceEdit(undone, originalText, original).references,
    ).toEqual([]);

    const option = selectableWorkerReferences(undone, original).find(
      ({ reference }) => reference.taskId === "second",
    )!;
    const reselected = selectEditedWorkerReference(
      undone,
      option.reference,
      option.span,
      original,
    );
    const withoutMention = updateWorkerReferenceEdit(
      reselected,
      "Only summarize",
      original,
    );
    const restored = updateWorkerReferenceEdit(withoutMention, text, original);
    expect(restored.ambiguous).toEqual([]);
    expect(restored.references).toEqual([
      { ...original[1], mentionSpans: [{ start: 15, end: 21 }] },
    ]);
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
