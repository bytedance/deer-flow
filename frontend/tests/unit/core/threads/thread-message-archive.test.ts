import type { Message } from "@langchain/langgraph-sdk";
import { describe, expect, it } from "@rstest/core";

import { groupMessages } from "@/core/messages/utils";
import {
  buildThreadMessageArchiveUrl,
  combineArchivedAndJournalMessages,
  mergeTransientHistoryBridge,
  restoreReconnectedTurnMessageOrder,
} from "@/core/threads/hooks";

describe("combineArchivedAndJournalMessages", () => {
  it("prepends archived messages before newer journal messages in chronological order", () => {
    const archived: Message[] = [
      { id: "m-1", type: "human", content: "old question" },
      { id: "m-2", type: "ai", content: "old answer" },
    ];
    const journal: Message[] = [
      { id: "m-3", type: "human", content: "new question" },
      { id: "m-4", type: "ai", content: "new answer" },
    ];

    const combined = combineArchivedAndJournalMessages(archived, journal);
    expect(combined.map((message) => message.id)).toEqual([
      "m-1",
      "m-2",
      "m-3",
      "m-4",
    ]);
  });

  it("keeps canonical journal copies and positions when archive overlaps journal", () => {
    const archived: Message[] = [
      { id: "m-1", type: "human", content: "old question" },
      { id: "m-2", type: "ai", content: "stale archived copy" },
    ];
    const journal: Message[] = [
      {
        id: "m-2",
        type: "ai",
        content: "canonical journal copy",
        additional_kwargs: { __deerflow_seq: 10 },
      },
      {
        id: "m-3",
        type: "human",
        content: "new question",
        additional_kwargs: { __deerflow_seq: 11 },
      },
    ];

    const combined = combineArchivedAndJournalMessages(archived, journal);
    expect(combined.map((message) => message.id)).toEqual([
      "m-1",
      "m-2",
      "m-3",
    ]);
    expect(combined[1]?.content).toBe("canonical journal copy");
    expect(combined[1]?.additional_kwargs).toEqual({ __deerflow_seq: 10 });
  });

  it("excludes archived messages belonging to superseded runs while retaining unjournaled history", () => {
    const archived: Message[] = [
      { id: "legacy-1", type: "human", content: "unjournaled prompt" },
      {
        id: "old-ai-1",
        type: "ai",
        content: "superseded step 1",
        run_id: "run-superseded",
      } as Message,
      {
        id: "old-tool-1",
        type: "tool",
        content: "superseded tool 1",
        tool_call_id: "tc-1",
        run_id: "run-superseded",
      } as Message,
      {
        id: "kept-ai-1",
        type: "ai",
        content: "visible archived turn",
        run_id: "run-kept",
      } as Message,
    ];
    const journal: Message[] = [
      { id: "prompt-2", type: "human", content: "current prompt" },
      {
        id: "regen-ai-2",
        type: "ai",
        content: "regenerated answer",
        run_id: "run-regen",
      } as Message,
    ];

    const combined = combineArchivedAndJournalMessages(
      archived,
      journal,
      new Set(["run-superseded"]),
    );
    expect(combined.map((message) => message.id)).toEqual([
      "legacy-1",
      "kept-ai-1",
      "prompt-2",
      "regen-ai-2",
    ]);
  });

  it("places an archive-only reply after its shared journaled prompt through reconnect ordering", () => {
    const archived: Message[] = [
      { id: "p-1", type: "human", content: "archived prompt 1" },
      { id: "r-1", type: "ai", content: "archived reply 1" },
    ];
    const journal: Message[] = [
      {
        id: "p-1",
        type: "human",
        content: "canonical prompt 1",
        run_id: "run-1",
        additional_kwargs: { __deerflow_seq: 1 },
      } as unknown as Message,
      {
        id: "p-2",
        type: "human",
        content: "canonical prompt 2",
        run_id: "run-2",
        additional_kwargs: { __deerflow_seq: 2 },
      } as unknown as Message,
      {
        id: "r-2",
        type: "ai",
        content: "canonical reply 2",
        run_id: "run-2",
        additional_kwargs: { __deerflow_seq: 3 },
      } as unknown as Message,
    ];

    const combined = combineArchivedAndJournalMessages(archived, journal);
    const reconnected = restoreReconnectedTurnMessageOrder(combined);

    expect(combined.map((message) => message.id)).toEqual([
      "p-1",
      "r-1",
      "p-2",
      "r-2",
    ]);
    expect(reconnected.map((message) => message.id)).toEqual([
      "p-1",
      "r-1",
      "p-2",
      "r-2",
    ]);
    expect(reconnected[0]?.content).toBe("canonical prompt 1");
    expect(reconnected[0]?.additional_kwargs).toEqual({ __deerflow_seq: 1 });
  });

  it("weaves leading, between-anchor, and mid-turn archived gaps without displacing canonical journal turns", () => {
    const archived: Message[] = [
      { id: "p-0", type: "human", content: "earliest prompt" },
      { id: "r-0", type: "ai", content: "earliest reply" },
      { id: "p-1", type: "human", content: "archived p-1" },
      { id: "ai-1a", type: "ai", content: "archived mid-turn step" },
      { id: "p-2", type: "human", content: "archived p-2" },
      { id: "r-2", type: "ai", content: "archived r-2" },
    ];
    const journal: Message[] = [
      {
        id: "p-1",
        type: "human",
        content: "canonical p-1",
        additional_kwargs: { __deerflow_seq: 10 },
      },
      {
        id: "ai-1b",
        type: "ai",
        content: "canonical later step in turn 1",
        additional_kwargs: { __deerflow_seq: 11 },
      },
      {
        id: "p-2",
        type: "human",
        content: "canonical p-2",
        additional_kwargs: { __deerflow_seq: 12 },
      },
      {
        id: "p-3",
        type: "human",
        content: "canonical p-3",
        additional_kwargs: { __deerflow_seq: 13 },
      },
      {
        id: "r-3",
        type: "ai",
        content: "canonical r-3",
        additional_kwargs: { __deerflow_seq: 14 },
      },
    ];

    const combined = combineArchivedAndJournalMessages(archived, journal);
    expect(combined.map((message) => message.id)).toEqual([
      "p-0",
      "r-0",
      "p-1",
      "ai-1a",
      "ai-1b",
      "p-2",
      "r-2",
      "p-3",
      "r-3",
    ]);
    expect(combined[2]?.content).toBe("canonical p-1");
    expect(combined[5]?.content).toBe("canonical p-2");
  });

  it("anchors mid-turn compacted steps by verified run_id when the prompt was rescued out of archive", () => {
    const archived: Message[] = [
      { id: "legacy-0", type: "human", content: "unjournaled turn 0" },
      {
        id: "ai-1",
        type: "ai",
        content: "compacted step 1",
        run_id: "run-1",
      } as unknown as Message,
      {
        id: "tool-1",
        type: "tool",
        content: "compacted tool 1",
        tool_call_id: "tc-1",
        run_id: "run-1",
      } as unknown as Message,
    ];
    const journal: Message[] = [
      {
        id: "p-0",
        type: "human",
        content: "turn 0 journaled",
        run_id: "run-0",
      } as unknown as Message,
      {
        id: "r-0",
        type: "ai",
        content: "turn 0 reply",
        run_id: "run-0",
      } as unknown as Message,
      {
        id: "p-1",
        type: "human",
        content: "turn 1 prompt",
        run_id: "run-1",
      } as unknown as Message,
      {
        id: "final-1",
        type: "ai",
        content: "turn 1 final answer",
        run_id: "run-1",
      } as unknown as Message,
    ];

    const combined = combineArchivedAndJournalMessages(archived, journal);
    expect(combined.map((message) => message.id)).toEqual([
      "legacy-0",
      "p-0",
      "r-0",
      "p-1",
      "ai-1",
      "tool-1",
      "final-1",
    ]);
  });

  it("uses verified run anchors after an older shared turn through reconnect ordering and grouping", () => {
    const archived: Message[] = [
      { id: "p-1", type: "human", content: "turn 1 prompt" },
      { id: "r-1", type: "ai", content: "turn 1 answer" },
      {
        id: "ai-2",
        type: "ai",
        content: "turn 2 tool call",
        tool_calls: [{ id: "tc-2", name: "bash", args: {} }],
        run_id: "run-2",
      } as unknown as Message,
      {
        id: "tool-2",
        type: "tool",
        content: "turn 2 tool result",
        tool_call_id: "tc-2",
        run_id: "run-2",
      } as unknown as Message,
    ];
    const journal: Message[] = [
      {
        id: "p-1",
        type: "human",
        content: "canonical turn 1 prompt",
        run_id: "run-1",
        additional_kwargs: { __deerflow_seq: 1 },
      } as unknown as Message,
      {
        id: "r-1",
        type: "ai",
        content: "canonical turn 1 answer",
        run_id: "run-1",
        additional_kwargs: { __deerflow_seq: 2 },
      } as unknown as Message,
      {
        id: "p-2",
        type: "human",
        content: "turn 2 prompt",
        run_id: "run-2",
        additional_kwargs: { __deerflow_seq: 3 },
      } as unknown as Message,
      {
        id: "final-2",
        type: "ai",
        content: "turn 2 final answer",
        run_id: "run-2",
        additional_kwargs: { __deerflow_seq: 4 },
      } as unknown as Message,
      {
        id: "p-3",
        type: "human",
        content: "turn 3 prompt",
        run_id: "run-3",
        additional_kwargs: { __deerflow_seq: 5 },
      } as unknown as Message,
      {
        id: "r-3",
        type: "ai",
        content: "turn 3 answer",
        run_id: "run-3",
        additional_kwargs: { __deerflow_seq: 6 },
      } as unknown as Message,
    ];

    const combined = combineArchivedAndJournalMessages(archived, journal);
    const reconnected = restoreReconnectedTurnMessageOrder(combined);
    const groupedIds = groupMessages(reconnected, (group) => ({
      type: group.type,
      ids: group.messages.map((message) => message.id),
    }));

    expect(reconnected.map((message) => message.id)).toEqual([
      "p-1",
      "r-1",
      "p-2",
      "ai-2",
      "tool-2",
      "final-2",
      "p-3",
      "r-3",
    ]);
    expect(groupedIds).toEqual([
      { type: "human", ids: ["p-1"] },
      { type: "assistant", ids: ["r-1"] },
      { type: "human", ids: ["p-2"] },
      { type: "assistant:processing", ids: ["ai-2", "tool-2"] },
      { type: "assistant", ids: ["final-2"] },
      { type: "human", ids: ["p-3"] },
      { type: "assistant", ids: ["r-3"] },
    ]);
  });

  it("constrains run anchors to stay within neighboring shared message anchors", () => {
    const archived: Message[] = [
      { id: "p-1", type: "human", content: "turn 1" },
      {
        id: "step-out-of-window",
        type: "ai",
        content: "step tagged with later run",
        run_id: "run-3",
      } as unknown as Message,
      { id: "p-2", type: "human", content: "turn 2" },
    ];
    const journal: Message[] = [
      {
        id: "p-1",
        type: "human",
        content: "turn 1",
        run_id: "run-1",
      } as unknown as Message,
      {
        id: "p-2",
        type: "human",
        content: "turn 2",
        run_id: "run-2",
      } as unknown as Message,
      {
        id: "p-3",
        type: "human",
        content: "turn 3",
        run_id: "run-3",
      } as unknown as Message,
      {
        id: "r-3",
        type: "ai",
        content: "reply 3",
        run_id: "run-3",
      } as unknown as Message,
    ];

    const combined = combineArchivedAndJournalMessages(archived, journal);
    expect(combined.map((message) => message.id)).toEqual([
      "p-1",
      "step-out-of-window",
      "p-2",
      "p-3",
      "r-3",
    ]);
  });

  it("places cycle-1 compacted steps after their own prompt even when cycle-2 archived the rescued prompt later", () => {
    const archived: Message[] = [
      {
        id: "ai-1",
        type: "ai",
        content: "cycle-1 compacted step",
        run_id: "run-1",
      } as unknown as Message,
      {
        id: "tool-1",
        type: "tool",
        content: "cycle-1 compacted tool",
        tool_call_id: "tc-1",
        run_id: "run-1",
      } as unknown as Message,
      { id: "p-1", type: "human", content: "prompt archived in cycle 2" },
      { id: "final-1", type: "ai", content: "final 1 archived in cycle 2" },
    ];
    const journal: Message[] = [
      {
        id: "p-1",
        type: "human",
        content: "canonical prompt 1",
        run_id: "run-1",
      } as unknown as Message,
      {
        id: "final-1",
        type: "ai",
        content: "canonical final 1",
        run_id: "run-1",
      } as unknown as Message,
      {
        id: "p-2",
        type: "human",
        content: "prompt 2",
        run_id: "run-2",
      } as unknown as Message,
      {
        id: "r-2",
        type: "ai",
        content: "reply 2",
        run_id: "run-2",
      } as unknown as Message,
    ];

    const combined = combineArchivedAndJournalMessages(archived, journal);
    expect(combined.map((message) => message.id)).toEqual([
      "p-1",
      "ai-1",
      "tool-1",
      "final-1",
      "p-2",
      "r-2",
    ]);
  });

  it("anchors earlier compacted steps after the opening prompt when a run also has a steered human input", () => {
    const archived: Message[] = [
      {
        id: "ai-1",
        type: "ai",
        content: "compacted step before steer",
        run_id: "run-1",
      } as unknown as Message,
    ];
    const journal: Message[] = [
      {
        id: "p-1",
        type: "human",
        content: "opening prompt",
        run_id: "run-1",
      } as unknown as Message,
      {
        id: "p-1-steer",
        type: "human",
        content: "mid-run steer",
        run_id: "run-1",
      } as unknown as Message,
      {
        id: "final-1",
        type: "ai",
        content: "final answer",
        run_id: "run-1",
      } as unknown as Message,
    ];

    const combined = combineArchivedAndJournalMessages(archived, journal);
    expect(combined.map((message) => message.id)).toEqual([
      "p-1",
      "ai-1",
      "p-1-steer",
      "final-1",
    ]);
  });

  it("returns the journal array reference when archive is empty or fully overlapped", () => {
    const journal: Message[] = [{ id: "m-1", type: "human", content: "hello" }];
    expect(combineArchivedAndJournalMessages([], journal)).toBe(journal);
    expect(
      combineArchivedAndJournalMessages(
        [{ id: "m-1", type: "human", content: "hello" }],
        journal,
      ),
    ).toBe(journal);
  });
});

describe("mergeTransientHistoryBridge", () => {
  it("preserves verified run_id when a live refresh omits it", () => {
    const withRunId = {
      id: "ai-1",
      type: "ai",
      content: "step 1",
      run_id: "run-1",
    } as unknown as Message;
    const liveRefreshWithoutRunId: Message = {
      id: "ai-1",
      type: "ai",
      content: "step 1 updated",
    };

    const merged = mergeTransientHistoryBridge(
      [withRunId],
      [liveRefreshWithoutRunId],
    );
    expect(merged).toHaveLength(1);
    expect(merged[0]?.content).toBe("step 1 updated");
    expect((merged[0] as unknown as { run_id?: string }).run_id).toBe("run-1");
  });
});

describe("buildThreadMessageArchiveUrl", () => {
  it("encodes thread ids and handles empty or trailing-slash base URLs", () => {
    expect(buildThreadMessageArchiveUrl("", "thread/1")).toBe(
      "/api/threads/thread%2F1/message-archive",
    );
    expect(
      buildThreadMessageArchiveUrl("http://localhost:8001/", "thread-1"),
    ).toBe("http://localhost:8001/api/threads/thread-1/message-archive");
  });
});
