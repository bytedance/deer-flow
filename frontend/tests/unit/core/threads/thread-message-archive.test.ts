import type { Message } from "@langchain/langgraph-sdk";
import { describe, expect, it } from "@rstest/core";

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
