import type { Message } from "@langchain/langgraph-sdk";
import { expect, test } from "@rstest/core";

import { getMessageRunId } from "@/core/messages/run-duration";
import { getMessageGroups } from "@/core/messages/utils";
import { collectRenderedSubtasks } from "@/core/tasks/subtask-render";
import {
  buildVisibleHistoryMessages,
  mergeRenderedMessageLedger,
  mergeMessages,
  reconcileThreadHistoryRows,
  resolveThreadTransientHistoryBridge,
  resolveTransientHistoryBridge,
} from "@/core/threads/hooks";
import {
  dedupeMessagesByIdentity,
  groupCheckpointTaskResults,
  insertByTrustedSeq,
  MESSAGE_SEQ_KEY,
  mergeMessages as mergeMessagesFromModule,
  messageIdentity,
  trustedMessageSeq,
  withRecoveredInputSeq,
} from "@/core/threads/message-order";
import type { RunMessage } from "@/core/threads/types";

// mergeMessages is re-exported from hooks for compatibility; both names must
// resolve to the same implementation.
expect(mergeMessagesFromModule).toBe(mergeMessages);

function msg(
  id: string,
  type: "human" | "ai" | "tool" | "system",
  content: string,
  seq?: number,
  extra?: Record<string, unknown>,
): Message {
  return {
    id,
    type,
    content,
    ...(extra ?? {}),
    additional_kwargs: seq !== undefined ? { [MESSAGE_SEQ_KEY]: seq } : {},
  } as Message;
}

function withKwargs(
  message: Message,
  kwargs: Record<string, unknown>,
): Message {
  return {
    ...message,
    additional_kwargs: { ...message.additional_kwargs, ...kwargs },
  } as Message;
}

function row(
  runId: string,
  seq: number,
  content: Message,
  index = 0,
): RunMessage {
  return {
    run_id: runId,
    seq,
    content,
    metadata: { caller: "lead_agent" },
    created_at: `2026-09-08T00:00:${String(index).padStart(2, "0")}Z`,
  };
}

function seqsOf(messages: Message[]): unknown[] {
  return messages.map(
    (message) => message.additional_kwargs?.[MESSAGE_SEQ_KEY],
  );
}

function idsOf(messages: Message[]): (string | undefined)[] {
  return messages.map((message) => message.id);
}

test("only matching checkpoint slots can display a result on a live dispatch", () => {
  const dispatch = msg("dispatch", "ai", "", undefined, {
    tool_calls: [{ name: "task", id: "call_0", args: {} }],
  });
  const pending = withKwargs(
    msg("result", "tool", "", undefined, { tool_call_id: "call_0" }),
    { run_id: "r", subagent_pending: true },
  );
  const result = withKwargs(
    msg("result", "tool", "done", 19, { tool_call_id: "call_0" }),
    { run_id: "r", subagent_status: "completed" },
  );
  const steer = msg("steer", "human", "Change format");
  const merged = [dispatch, steer, result];
  const checkpoint = [dispatch, pending, steer];
  expect(groupCheckpointTaskResults(merged, checkpoint)).toEqual([
    dispatch,
    result,
    steer,
  ]);
  expect(merged).toEqual([dispatch, steer, result]);
  expect(trustedMessageSeq(result)).toBe(19);
  for (const mismatch of [
    { ...pending, id: "other" },
    withKwargs(pending, { run_id: "different" }),
    { ...pending, tool_call_id: "other" },
  ]) {
    expect(
      groupCheckpointTaskResults(merged, [dispatch, mismatch, steer]),
    ).toBe(merged);
  }
  const mixed = msg("dispatch", "ai", "", undefined, {
    tool_calls: [
      { name: "task", id: "call_0", args: {} },
      { name: "read_file", id: "read", args: {} },
    ],
  });
  // A sibling without a stable message ID must not be stranded before its caller.
  for (const id of ["file", ""]) {
    const read = msg(id, "tool", "file contents", undefined, {
      tool_call_id: "read",
    });
    const view = groupCheckpointTaskResults(
      [mixed, read, steer, result],
      [mixed, pending, read, steer],
    );
    expect(view).toEqual([mixed, result, read, steer]);
  }
  const anchored = [withKwargs(dispatch, { deerflow_seq: 12 }), steer, result];
  expect(groupCheckpointTaskResults(anchored, checkpoint)).toBe(anchored);
});

test.each(["delayed", "reused ID"])(
  "a mixed task keeps its result above Steer after merging a partial page (%s)",
  (scenario) => {
    const task = { name: "task", id: "call_0", args: {} };
    const read = { name: "read_file", id: "read", args: {} };
    const dispatch = msg("dispatch", "ai", "", undefined, {
      tool_calls: [task, read],
    });
    const slot = msg("result", "tool", "", undefined, {
      tool_call_id: task.id,
    });
    const pending = withKwargs(slot, { run_id: "r", subagent_pending: true });
    const file = msg("file", "tool", "file contents", undefined, {
      tool_call_id: read.id,
    });
    const steer = withKwargs(msg("steer", "human", "Change format"), {
      run_input_id: "input",
    });
    const checkpoint = [dispatch, pending, file, steer];
    const done = withKwargs(slot, { subagent_status: "completed" });
    const failed = withKwargs(
      { ...slot, id: "other" },
      { subagent_status: "failed" },
    );
    const next = msg("next", "ai", "", undefined, { tool_calls: [task] });
    const page =
      scenario === "delayed" ? [file, steer, done] : [done, failed, next];
    const history = buildVisibleHistoryMessages(
      page.map((m, i) => row("r", 17 + i, m)),
      new Set(),
    );
    const merged = mergeMessages(history, checkpoint, []);
    const display = groupCheckpointTaskResults(merged, checkpoint);
    const groups = getMessageGroups(display);
    const rendered = collectRenderedSubtasks(
      groups,
      { isLoading: false, hasMoreHistory: true },
      "Failed",
      "Task",
    );
    const index = groups.findIndex((group) => group.id === dispatch.id);
    const card = rendered.byGroup.get(index)?.get(task.id);
    expect(card?.task.status).toBe("completed");
    expect(card?.resultMessage?.id).toBe(done.id);
    expect(idsOf(display.slice(-4))).toEqual([
      "dispatch",
      "result",
      "file",
      "steer",
    ]);
    if (scenario === "delayed")
      expect(seqsOf(display)).toEqual([undefined, 19, 17, 18]);
    else expect(idsOf(display.slice(0, -4))).toEqual(["other", "next"]);
  },
);

function taskResult(seq?: number) {
  return msg("result", "tool", "", seq, { name: "task", tool_call_id: "call" });
}

test("a pending checkpoint copy cannot replace the same Run's completed task result", () => {
  const completed = withKwargs(
    {
      ...msg("result-1", "tool", "Completed"),
      tool_call_id: "reused",
    } as Message,
    { run_id: "run-1", subagent_status: "completed" },
  );
  const pending = withKwargs(
    {
      ...msg("result-1", "tool", "Pending"),
      tool_call_id: "reused",
    } as Message,
    { run_id: "run-1", subagent_pending: true },
  );
  expect(dedupeMessagesByIdentity([completed, pending])).toEqual([completed]);
  // Provider call IDs may be reused by later Runs. Keep their pending result.
  const later = withKwargs({ ...pending, id: "result-2" }, { run_id: "run-2" });
  expect(dedupeMessagesByIdentity([completed, later])).toEqual([
    completed,
    later,
  ]);
  const sameRun = withKwargs(later, { run_id: "run-1" });
  expect(dedupeMessagesByIdentity([completed, sameRun])).toEqual([
    completed,
    sameRun,
  ]);
});

test("a matching terminal task wins when both copies lack a run ID", () => {
  const task = taskResult(14);
  const terminal = withKwargs(task, { subagent_status: "completed" });
  const pending = withKwargs(task, { subagent_pending: true });
  expect(dedupeMessagesByIdentity([terminal, pending])).toEqual([terminal]);
  expect(mergeMessages([terminal], [pending], [])).toEqual([terminal]);
  const scoped = withKwargs(pending, { run_id: "other" });
  expect(dedupeMessagesByIdentity([terminal, scoped])).toEqual([scoped]);
});

test("a stale live placeholder cannot replace a terminal result from the same run", () => {
  const task = taskResult(14);
  const pending = withKwargs(task, { run_id: "run-1", subagent_pending: true });
  for (const status of [
    "completed",
    "failed",
    "cancelled",
    "timed_out",
    "polling_timed_out",
  ]) {
    const terminal = {
      ...withKwargs(task, { subagent_status: status }),
      run_id: "run-1",
    };
    expect(mergeMessages([terminal], [pending], [])).toEqual([terminal]);
    expect(mergeMessages([pending], [terminal], [])).toEqual([terminal]);
    const otherRun = withKwargs(pending, { run_id: "run-2" });
    const [merged] = mergeMessages([terminal], [otherRun], []);
    expect(merged?.additional_kwargs?.subagent_pending).toBe(true);
    expect(getMessageRunId(merged!)).toBe("run-2");
  }
});

test("partial history refresh cannot revert an anchored task to pending", () => {
  const task = taskResult();
  const pending = row("run", 14, withKwargs(task, { subagent_pending: true }));
  const completed = row(
    "run",
    19,
    withKwargs(task, { subagent_status: "completed" }),
  );
  const retained = reconcileThreadHistoryRows([], [pending, completed], false);
  expect(retained).toEqual([{ ...completed, seq: 14 }]);
  expect(reconcileThreadHistoryRows(retained, [pending], false)).toBe(retained);
  expect(
    reconcileThreadHistoryRows(retained, [{ ...pending, seq: 20 }], false),
  ).toBe(retained);
  expect(reconcileThreadHistoryRows(retained, [], true)).toEqual([]);
});

test("id-less task messages cannot supersede unrelated pending calls", () => {
  const result = withKwargs(
    msg("", "tool", "", undefined, { tool_call_id: "one" }),
    { run_id: "run", subagent_status: "completed" },
  );
  const pending = withKwargs(
    msg("", "tool", "", undefined, { tool_call_id: "two" }),
    { run_id: "run", subagent_pending: true },
  );
  expect(dedupeMessagesByIdentity([result, pending])).toEqual([
    result,
    pending,
  ]);
});

test("messageIdentity collapses X and X__user and keys tools by message id", () => {
  expect(messageIdentity(msg("req-1", "human", "q"))).toBe("message:req-1");
  expect(messageIdentity(msg("req-1__user", "human", "q"))).toBe(
    "message:req-1",
  );
  // Only human copies collapse: a hidden system reminder legitimately reuses
  // the original id and keeps its own identity.
  expect(messageIdentity(msg("req-1", "system", "reminder"))).toBe(
    "message:req-1",
  );
  expect(
    messageIdentity({
      id: "tool-own-id",
      type: "tool",
      content: "result",
      tool_call_id: "call-1",
    } as Message),
  ).toBe("message:tool-own-id");
});

test("trustedMessageSeq accepts only positive safe integers", () => {
  expect(trustedMessageSeq(msg("a", "ai", "x", 3))).toBe(3);
  expect(trustedMessageSeq(msg("a", "ai", "x"))).toBeUndefined();
  const invalid = [
    null,
    "7",
    Number.NaN,
    1.5,
    0,
    -2,
    Number.MAX_SAFE_INTEGER + 1,
  ];
  for (const value of invalid) {
    expect(
      trustedMessageSeq(
        withKwargs(msg("a", "ai", "x"), { [MESSAGE_SEQ_KEY]: value }),
      ),
      `seq=${String(value)}`,
    ).toBeUndefined();
  }
});

test("live content refresh without seq preserves seq, run_id, and turn_duration", () => {
  const history = [
    withKwargs(
      {
        ...msg("h1", "human", "question", 1),
        run_id: "run-1",
      } as unknown as Message,
      { turn_duration: 42 },
    ),
    msg("a1", "ai", "draft", 2),
  ];
  const live = [msg("h1", "human", "question"), msg("a1", "ai", "final")];

  const merged = mergeMessages(history, live, []);

  expect(idsOf(merged)).toEqual(["h1", "a1"]);
  expect(merged.map((message) => message.content)).toEqual([
    "question",
    "final",
  ]);
  expect(seqsOf(merged)).toEqual([1, 2]);
  expect(getMessageRunId(merged[0]!)).toBe("run-1");
  expect(merged[0]!.additional_kwargs?.turn_duration).toBe(42);
});

test("hidden control copy never overwrites the visible human or its position", () => {
  // DynamicContextMiddleware shape: hidden SystemMessage(id=X) plus the
  // visible HumanMessage(id=X__user). One visible message survives, carrying
  // the trusted position.
  const hiddenControl = withKwargs(msg("req-1", "system", "reminder", 4), {
    hide_from_ui: true,
  });
  const visibleHuman = msg("req-1__user", "human", "real question", 5);

  const merged = mergeMessages(
    [visibleHuman],
    [hiddenControl, msg("req-1__user", "human", "real question")],
    [],
  );

  expect(idsOf(merged)).toEqual(["req-1__user"]);
  // The surviving message is the visible human — never the hidden control —
  // and the hidden reminder's earlier row does not drag it off its visible
  // position.
  expect(merged[0]!.type).toBe("human");
  expect(merged[0]!.additional_kwargs?.[MESSAGE_SEQ_KEY]).toBe(5);
});

test("copies of one tool result dedupe by message id and keep the known position", () => {
  const historyTool = {
    id: "tool-result",
    type: "tool",
    content: "partial",
    tool_call_id: "call-1",
    additional_kwargs: { [MESSAGE_SEQ_KEY]: 6 },
  } as Message;
  const liveTool = {
    id: "tool-result",
    type: "tool",
    content: "complete",
    tool_call_id: "call-1",
  } as Message;

  const merged = mergeMessages(
    [msg("h1", "human", "q", 5), historyTool],
    [msg("h1", "human", "q"), liveTool],
    [],
  );

  expect(merged).toHaveLength(2);
  const tool = merged.find((message) => message.type === "tool")!;
  expect(tool.content).toBe("complete");
  expect(tool.tool_call_id).toBe("call-1");
  expect(tool.additional_kwargs?.[MESSAGE_SEQ_KEY]).toBe(6);
});

test.each(["run-a", "run-b"])(
  "reused tool-call ids preserve both results and positions (second run %s)",
  (secondRunId) => {
    const first = msg("tool-first", "tool", "first result", 3, {
      tool_call_id: "call_0",
    });
    const second = msg("tool-second", "tool", "second result", 6, {
      tool_call_id: "call_0",
    });
    const history = buildVisibleHistoryMessages(
      [
        row("run-a", 2, msg("assistant-first", "ai", "search one")),
        row("run-a", 3, first),
        row(secondRunId, 5, msg("assistant-second", "ai", "search two")),
        row(secondRunId, 6, second),
        row(secondRunId, 7, { ...second, content: "complete second result" }),
      ],
      new Set(),
    );
    const live = [
      msg("assistant-second", "ai", "search two"),
      msg("tool-second", "tool", "replayed second result", undefined, {
        tool_call_id: "call_0",
      }),
    ];

    const results = mergeMessages(history, live, []).filter(
      (message) => message.type === "tool",
    );
    expect(idsOf(results)).toEqual(["tool-first", "tool-second"]);
    expect(results.map((message) => message.content)).toEqual([
      "first result",
      "replayed second result",
    ]);
    expect(seqsOf(results)).toEqual([3, 6]);
  },
);

test("legacy tool results without message ids are not merged by provider id", () => {
  const first = {
    type: "tool",
    tool_call_id: "call_0",
    content: "first",
  } as Message;
  const second = { ...first, content: "second" } as Message;
  expect(messageIdentity(first)).toBeUndefined();
  expect(dedupeMessagesByIdentity([first, second])).toEqual([first, second]);
});

test("invalid seq values never overwrite a trusted position or break the merge", () => {
  const invalid = [null, "7", Number.NaN, 1.5, Number.MAX_SAFE_INTEGER + 1];
  for (const bad of invalid) {
    const history = [msg("h1", "human", "q", 3), msg("a1", "ai", "a", 4)];
    const live = [
      withKwargs(msg("h1", "human", "q"), { [MESSAGE_SEQ_KEY]: bad }),
      withKwargs(msg("a1", "ai", "a2"), { [MESSAGE_SEQ_KEY]: bad }),
    ];
    const merged = mergeMessages(history, live, []);
    expect(idsOf(merged), `seq=${String(bad)}`).toEqual(["h1", "a1"]);
    expect(seqsOf(merged), `seq=${String(bad)}`).toEqual([3, 4]);
    expect(merged[1]!.content).toBe("a2");
  }
});

test("a live-only message with seq fills the window-internal gap (1,3,5 + 2,5)", () => {
  const history = [
    msg("h1", "human", "first", 1),
    msg("a1", "ai", "second", 3),
    msg("a2", "ai", "last", 5),
  ];
  const live = [msg("h2", "human", "middle", 2), msg("a2", "ai", "last", 5)];

  expect(seqsOf(mergeMessages(history, live, []))).toEqual([1, 2, 3, 5]);
});

test("seq positions merge even when the two sides share no identity", () => {
  const history = [
    msg("old-1", "human", "old q", 10),
    msg("old-2", "ai", "old a", 11),
  ];
  const live = [
    msg("rescued", "human", "rescued turn", 2),
    msg("tail-step", "ai", "streaming step"),
  ];

  const merged = mergeMessages(history, live, []);

  expect(idsOf(merged)).toEqual(["rescued", "old-1", "old-2", "tail-step"]);
});

test("two no-seq segments between known anchors keep their internal order", () => {
  const history = [msg("h1", "human", "q1", 1), msg("a9", "ai", "a9", 9)];
  const live = [
    msg("h1", "human", "q1"),
    msg("s1", "ai", "step 1"),
    msg("s2", "tool", "step 2"),
    msg("a9", "ai", "a9"),
    msg("s3", "ai", "step 3"),
    msg("s4", "ai", "step 4"),
  ];

  const merged = mergeMessages(history, live, []);

  expect(idsOf(merged)).toEqual(["h1", "s1", "s2", "a9", "s3", "s4"]);
});

test("repeated feed updates keep latest content at the earliest visible position", () => {
  // Real feed shape for an identity persisted by several run events: the same
  // message id occupies multiple rows. The backend resolves such an identity
  // to its earliest feed position (get_message_seqs), so the visible copy
  // must carry the newest content with the earliest seq.
  const rows = [
    row("run-1", 1, msg("h1", "human", "question"), 0),
    row("run-1", 2, msg("a1", "ai", "first draft"), 1),
    row("run-1", 3, msg("a1", "ai", "updated answer"), 2),
  ];

  const visible = buildVisibleHistoryMessages(rows, new Set());

  expect(visible.map((message) => message.content)).toEqual([
    "question",
    "updated answer",
  ]);
  expect(seqsOf(visible)).toEqual([1, 2]);
});

test("a hidden control row does not contribute the visible position", () => {
  const hiddenRow = row(
    "run-1",
    2,
    withKwargs(msg("req-1", "system", "reminder"), { hide_from_ui: true }),
    0,
  );
  const visibleRow = row("run-1", 5, msg("req-1__user", "human", "q"), 1);

  const visible = buildVisibleHistoryMessages(
    [visibleRow, hiddenRow],
    new Set(),
  );

  expect(visible).toHaveLength(1);
  expect(visible[0]!.type).toBe("human");
  // Earliest *visible* row wins; the hidden control copy at seq 2 must not
  // pull the user message forward.
  expect(visible[0]!.additional_kwargs?.[MESSAGE_SEQ_KEY]).toBe(5);
});

test("an established seq order is never reversed by a conflicting live order", () => {
  const history = [msg("h1", "human", "q", 1), msg("a1", "ai", "a", 2)];
  // Live delivers the same identities in inverted order: the skeleton keeps
  // the server-settled sequence.
  const live = [msg("a1", "ai", "a", 2), msg("h1", "human", "q", 1)];

  expect(seqsOf(mergeMessages(history, live, []))).toEqual([1, 2]);
});

test("merging is idempotent and insensitive to duplicate redelivery order", () => {
  const history = [
    msg("h1", "human", "q1", 1),
    msg("a1", "ai", "a1", 2),
    msg("h2", "human", "q2", 4),
  ];
  const live = [msg("a2", "ai", "a2 streaming", 5), msg("h2", "human", "q2")];
  const optimistic = [msg("opt-1", "human", "draft")];

  const once = mergeMessages(history, live, optimistic);
  const twice = mergeMessages(once, live, optimistic);
  expect(idsOf(twice)).toEqual(idsOf(once));
  expect(seqsOf(twice)).toEqual(seqsOf(once));

  // The same deterministic information delivered in a different order
  // converges to the same sequence (optimistic tail keeps arrival order).
  const reordered = mergeMessages(
    [...history].reverse(),
    [...live].reverse(),
    optimistic,
  );
  expect(idsOf(reordered)).toEqual(idsOf(once));
});

test("mergeMessages never mutates its inputs", () => {
  const history = [msg("h1", "human", "q", 1)];
  const live = [msg("h1", "human", "q"), msg("a1", "ai", "a")];
  const historySnapshot = JSON.stringify(history);
  const liveSnapshot = JSON.stringify(live);

  mergeMessages(history, live, []);

  expect(JSON.stringify(history)).toBe(historySnapshot);
  expect(JSON.stringify(live)).toBe(liveSnapshot);
});

test("two compactions with a moving window keep visible identities and never revive superseded runs", () => {
  // Turn 1 and 2 rendered; compaction 1 retains a tail; the page window moves;
  // compaction 2 fires. Across both cycles every displayed identity survives
  // in ascending seq order, and the superseded run's rows stay hidden.
  const supersededRun = "run-old";
  const rows = [
    row(supersededRun, 1, msg("h-old", "human", "superseded question"), 0),
    row(supersededRun, 2, msg("a-old", "ai", "superseded answer"), 1),
    row("run-2", 3, msg("h1", "human", "q1"), 2),
    row("run-2", 4, msg("a1", "ai", "a1"), 3),
    row("run-3", 5, msg("h2", "human", "q2"), 4),
    row("run-3", 6, msg("a2", "ai", "a2"), 5),
  ];
  const history = buildVisibleHistoryMessages(rows, new Set([supersededRun]));
  expect(idsOf(history)).toEqual(["h1", "a1", "h2", "a2"]);

  // First compaction: live window keeps only the recent tail.
  const firstLedger = mergeRenderedMessageLedger([], history);
  const firstCompactionLive = [msg("h2", "human", "q2"), msg("a2", "ai", "a2")];
  const afterFirst = mergeMessages(history, firstCompactionLive, []);
  expect(idsOf(afterFirst)).toEqual(["h1", "a1", "h2", "a2"]);

  // The window moves: the refreshed page no longer reaches turn 1. The
  // rendered ledger still anchors it.
  const movedWindow = [msg("h2", "human", "q2", 5), msg("a2", "ai", "a2", 6)];
  const ledger = mergeRenderedMessageLedger(firstLedger, movedWindow);
  // Second compaction removes everything again; the ledger plus the fresh
  // window must still reconstruct the full visible conversation in order.
  const afterSecond = mergeMessages(ledger, movedWindow, []);
  expect(idsOf(afterSecond)).toEqual(["h1", "a1", "h2", "a2"]);
  expect(seqsOf(afterSecond)).toEqual([3, 4, 5, 6]);
  // Superseded rows never reappear, even though the ledger has seen them not.
  expect(idsOf(afterSecond)).not.toContain("h-old");
  expect(idsOf(afterSecond)).not.toContain("a-old");
});

test("bridge resolution never inherits positions across threads", () => {
  const historyB = [msg("hb", "human", "thread B question", 1)];
  const transientA = [msg("ha", "human", "thread A rescued", 7)];

  // Wrong-thread bridge is rejected outright, seq or not.
  expect(
    resolveThreadTransientHistoryBridge(
      historyB,
      transientA,
      "thread-a",
      "thread-b",
    ),
  ).toBe(historyB);
});

test("bridge places a rescued message with trusted seq inside the loaded window", () => {
  const history = [msg("h1", "human", "q1", 1), msg("a1", "ai", "a1", 3)];
  const rescued = [msg("mid", "ai", "rescued step", 2)];

  const resolved = resolveTransientHistoryBridge(history, rescued);

  expect(idsOf(resolved)).toEqual(["h1", "mid", "a1"]);
  expect(seqsOf(resolved)).toEqual([1, 2, 3]);
});

test("insertByTrustedSeq keeps the tail for positions beyond every known seq", () => {
  const base = [msg("h1", "human", "q", 1), msg("a1", "ai", "a", 2)];
  const positioned = [msg("new", "ai", "late", 9)];
  expect(idsOf(insertByTrustedSeq(base, positioned))).toEqual([
    "h1",
    "a1",
    "new",
  ]);
  expect(insertByTrustedSeq(base, [])).toBe(base);
});

test("dedupeMessagesByIdentity keeps the last visible copy per identity", () => {
  const hidden = withKwargs(msg("x", "human", "hidden"), {
    hide_from_ui: true,
  });
  const visible = msg("x", "human", "visible");
  expect(dedupeMessagesByIdentity([hidden, visible])).toEqual([visible]);
});

test("a seq carried only by a hidden control copy still positions its visible twin", () => {
  // Fallback path: no *visible* copy of the identity carries a seq, so the
  // hidden control copy's valid seq is the only trustworthy position. Using
  // it keeps the visible twin inside the skeleton instead of dropping it to
  // the unpositioned tail; a visible copy with its own seq would win instead
  // (covered by the hidden-control test above).
  const hiddenControl = withKwargs(msg("m1", "system", "control", 2), {
    hide_from_ui: true,
  });
  const history = [
    msg("h0", "human", "q", 1),
    hiddenControl,
    msg("a3", "ai", "tail", 3),
  ];
  const live = [msg("m1", "ai", "visible twin")];

  const merged = mergeMessages(history, live, []);

  expect(idsOf(merged)).toEqual(["h0", "m1", "a3"]);
  expect(seqsOf(merged)).toEqual([1, 2, 3]);
  expect(merged[1]!.content).toBe("visible twin");
});

test("an echo's server sequence supersedes the recovered input position", () => {
  const input = withRecoveredInputSeq(msg("question", "human", "q"), 3);
  const first = msg("first", "ai", "step", 4);
  const answer = msg("answer", "ai", "reply", 53);
  const recovered = mergeMessages([first, answer], [input, answer], []);
  expect(idsOf(recovered)).toEqual(["question", "first", "answer"]);

  const echo = msg("question__user", "human", "q", 5);
  const merged = mergeMessages([first, answer], [...recovered, echo], []);
  expect(idsOf(merged)).toEqual(["first", "question__user", "answer"]);
  expect(seqsOf(merged)).toEqual([4, 5, 53]);
});

test("live-only sequenced results anchor preceding unsequenced steps", () => {
  const start = msg("start", "human", "start", 1);
  const end = msg("end", "ai", "end", 9);
  const step = msg("step", "ai", "step");
  const result = msg("result", "ai", "result", 3);
  expect(
    idsOf(mergeMessages([start, end], [start, step, result, end], [])),
  ).toEqual(["start", "step", "result", "end"]);
});

test.each([true, false])(
  "live-only sequenced results anchor trailing steps (shared identity: %s)",
  (shared) => {
    const start = msg("start", "human", "start", 1);
    const end = msg("end", "ai", "end", 9);
    const before = msg("before", "ai", "preceding step");
    const result = msg("result", "ai", "result", 3);
    const after = msg("after", "ai", "following step");
    const last = msg("last", "ai", "last step");
    const optimistic = msg("optimistic", "human", "next question");
    const live = [...(shared ? [start] : []), before, result, after, last];

    expect(idsOf(mergeMessages([start, end], live, [optimistic]))).toEqual([
      "start",
      "before",
      "result",
      "after",
      "last",
      "end",
      "optimistic",
    ]);
  },
);

test("a later shared anchor ends the live-only result's trailing segment", () => {
  const start = msg("start", "human", "start", 1);
  const result = msg("result", "ai", "result", 3);
  const shared = msg("shared", "ai", "shared", 5);
  const end = msg("end", "ai", "end", 9);
  const after = msg("after", "ai", "new step");

  expect(
    idsOf(
      mergeMessages([start, shared, end], [start, result, shared, after], []),
    ),
  ).toEqual(["start", "result", "shared", "end", "after"]);
});

test.each([2, 9])(
  "bridge preserves an unrendered prefix before a rescued seq anchor (history ends at %s)",
  (endSeq) => {
    const start = msg("old-start", "human", "old question", 1);
    const end = msg("old-end", "ai", "old answer", endSeq);
    const step = msg("step", "ai", "not rendered before compaction");
    const result = msg("result", "ai", "persisted result", 3);
    // Compaction can capture these messages before React commits a frame,
    // while canonical history still lacks both of them.
    const resolved = resolveTransientHistoryBridge(
      [start, end],
      [step, result],
    );
    const expected =
      endSeq < 3 ? [start, end, step, result] : [start, step, result, end];

    expect(resolved).toEqual(expected);
    expect(mergeMessages(resolved, [], [])).toEqual(expected);
    // Once history catches up, canonical content wins without duplicates.
    expect(resolveTransientHistoryBridge(expected, [step, result])).toBe(
      expected,
    );
  },
);

test("a rescued seq anchor preserves following steps before the first loaded anchor", () => {
  const start = msg("start", "human", "old question", 1);
  const end = msg("end", "ai", "old answer", 9);
  const before = msg("before", "ai", "preceding step");
  const result = msg("result", "ai", "persisted result", 3);
  const after = msg("after", "ai", "following step");

  expect(
    resolveTransientHistoryBridge([start, end], [before, result, after, end]),
  ).toEqual([start, before, result, after, end]);
});

test.each(["before", "after"] as const)(
  "bridge keeps an unsequenced step %s its rescued sequenced neighbor",
  (side) => {
    const start = msg("start", "human", "start", 1);
    const end = msg("end", "ai", "end", 9);
    const step = msg("step", "ai", "step");
    const result = msg("result", "ai", "result", 3);
    const rescued = side === "before" ? [step, result] : [result, step];
    const previous = [start, ...rescued, end];
    const order = previous.map((message) => messageIdentity(message)!);
    const resolved = resolveTransientHistoryBridge(
      [start, end],
      rescued,
      order,
      order,
    );
    expect(idsOf(resolved)).toEqual(idsOf(previous));
    expect(idsOf(mergeMessages(resolved, [], []))).toEqual(idsOf(previous));
  },
);

test("reconcile anchors a re-persisted message at its earliest seq", () => {
  // Same run, same message id, re-persisted under a later journal seq while
  // the older row only survives in the retained snapshot.
  const previousRows = [row("r1", 95, msg("m1", "ai", "partial"))];
  const currentRows = [row("r1", 130, msg("m1", "ai", "final"))];

  const reconciled = reconcileThreadHistoryRows(
    previousRows,
    currentRows,
    false,
  );

  expect(reconciled).toHaveLength(1);
  // earliest-seq-wins: the re-persisted update must not push the message
  // towards the tail of the thread.
  expect(reconciled[0]!.seq).toBe(95);
  // content converges to the newest copy.
  expect(reconciled[0]!.content).toBe(currentRows[0]!.content);

  const visible = buildVisibleHistoryMessages(reconciled, new Set());
  expect(visible).toHaveLength(1);
  expect(visible[0]!.additional_kwargs?.[MESSAGE_SEQ_KEY]).toBe(95);
  expect(visible[0]!.content).toBe("final");
});

test("reconcile still converges content for same-seq refreshed copies", () => {
  const previousRows = [row("r1", 95, msg("m1", "ai", "partial"))];
  const currentRows = [row("r1", 95, msg("m1", "ai", "final"))];

  const reconciled = reconcileThreadHistoryRows(
    previousRows,
    currentRows,
    false,
  );

  expect(reconciled).toHaveLength(1);
  expect(reconciled[0]!.seq).toBe(95);
  expect(reconciled[0]!.content).toBe(currentRows[0]!.content);
});

test.each([false, true])(
  "reconcile prefers the earliest visible row over a hidden control copy (complete=%s)",
  (isAuthoritativeComplete) => {
    const hidden = row(
      "r1",
      90,
      withKwargs(msg("req-1", "system", "reminder"), {
        hide_from_ui: true,
      }),
    );
    const middle = row("r1", 95, msg("m1", "ai", "earlier answer"));
    const visible = row("r1", 100, msg("req-1__user", "human", "question"));
    const refreshed = row(
      "r1",
      130,
      msg("req-1__user", "human", "updated question"),
    );
    const previousRows = [hidden, middle, visible];

    const reconciled = reconcileThreadHistoryRows(
      previousRows,
      [...previousRows, refreshed],
      isAuthoritativeComplete,
    );

    const human = reconciled.find((entry) => entry.content.type === "human")!;
    expect(human.seq).toBe(100);
    expect(human.content).toBe(refreshed.content);
    const messages = buildVisibleHistoryMessages(reconciled, new Set());
    expect(idsOf(messages)).toEqual(["m1", "req-1__user"]);
    expect(seqsOf(messages)).toEqual([95, 100]);
  },
);

test("reconcile falls back to the earliest hidden row when no visible copy exists", () => {
  const hidden = (content: string) =>
    withKwargs(msg("control", "system", content), { hide_from_ui: true });
  const previous = row("r1", 90, hidden("original reminder"));
  const refreshed = row("r1", 130, hidden("updated reminder"));

  const reconciled = reconcileThreadHistoryRows([previous], [refreshed], false);

  expect(reconciled).toHaveLength(1);
  expect(reconciled[0]!.seq).toBe(90);
  expect(reconciled[0]!.content).toBe(refreshed.content);
  expect(reconciled[0]!.content.additional_kwargs?.hide_from_ui).toBe(true);
});

test("reconcile sorts re-anchored rows and preserves a stable retained snapshot", () => {
  const original = row("r1", 95, msg("a1", "ai", "partial"));
  const middle = row("r1", 100, msg("m1", "ai", "middle"));
  const refreshed = row("r1", 130, msg("a1", "ai", "final"));
  const currentRows = [middle, refreshed];

  const reconciled = reconcileThreadHistoryRows(
    [original, middle],
    currentRows,
    false,
  );

  expect(reconciled.map((entry) => entry.seq)).toEqual([95, 100]);
  expect(reconciled[0]!.content).toBe(refreshed.content);
  expect(reconciled[1]).toBe(middle);
  expect(
    buildVisibleHistoryMessages(reconciled, new Set()).map(
      (entry) => entry.content,
    ),
  ).toEqual(["final", "middle"]);
  // Compare the sorted rows before taking the stable-output shortcut.
  expect(reconcileThreadHistoryRows(reconciled, currentRows, false)).toBe(
    reconciled,
  );
});
