import type { Message } from "@langchain/langgraph-sdk";
import { describe, expect, it } from "@rstest/core";

import {
  buildThreadMessageArchiveUrl,
  combineArchivedAndJournalMessages,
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
