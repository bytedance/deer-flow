import type { Message } from "@langchain/langgraph-sdk";
import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";

import { MessageList } from "@/components/workspace/messages/message-list";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";

rs.mock("use-stick-to-bottom", () => {
  const scrollRef = { current: null };
  return {
    useStickToBottomContext: () => ({
      isAtBottom: true,
      scrollRef,
      scrollToBottom: () => Promise.resolve(false),
      stopScroll: () => undefined,
    }),
  };
});
rs.mock("@/components/ai-elements/conversation", () => ({
  ConversationScrollButton: () => null,
  Conversation: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  ConversationContent: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
}));
rs.mock("@/components/workspace/messages/message-group", () => ({
  MessageGroup: () => <div data-testid="processing-group" />,
  getMessageGroupReasoningMessage: () => undefined,
}));
rs.mock("@/components/workspace/messages/message-list-item", () => ({
  MessageListItem: ({ message }: { message: Message }) => (
    <div data-testid={`item-${message.type}`}>
      {typeof message.content === "string" ? message.content : ""}
    </div>
  ),
}));
rs.mock("@/components/workspace/messages/subtask-card", () => ({
  SubtaskCard: () => null,
}));
rs.mock("@/components/workspace/messages/scheduled-task-card", () => ({
  ScheduledTaskCard: () => null,
  taskPagePath: (id: string) => `/workspace/scheduled-tasks?task_id=${id}`,
}));
rs.mock("next/link", () => ({
  default: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));

afterEach(() => {
  cleanup();
});

function receipt(
  id: string,
  toolCallId: string,
  taskId: string,
  title: string,
): Message {
  return {
    id,
    type: "tool",
    name: "start_background_task",
    tool_call_id: toolCallId,
    content: JSON.stringify({ task_id: taskId }),
    additional_kwargs: {
      background_task_id: taskId,
      background_task_title: title,
      background_task_status: "running",
    },
  } as Message;
}

function renderList(messages: Message[]) {
  const client = new QueryClient();
  return render(
    <QueryClientProvider client={client}>
      <I18nContext.Provider
        value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
      >
        <MessageList
          threadId="thread-1"
          thread={
            {
              messages,
              isLoading: false,
              isThreadLoading: false,
              values: {},
              getMessagesMetadata: () => undefined,
            } as unknown as React.ComponentProps<typeof MessageList>["thread"]
          }
        />
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
}

describe("MessageList with ordinary tool history", () => {
  it.each([
    [
      "JSON-encoded calls",
      JSON.stringify([{ id: "c1", name: "bash", args: {} }]),
    ],
    ["a missing tool name", [{ id: "c1", args: {} }]],
  ] as const)("renders the conversation with %s", (_, toolCalls) => {
    renderList([
      { id: "h1", type: "human", content: "Check the output" },
      {
        id: "ai-1",
        type: "ai",
        content: "",
        tool_calls: toolCalls,
      } as unknown as Message,
      { id: "ai-2", type: "ai", content: "The check finished." },
    ]);

    expect(screen.getByText("The check finished.")).toBeDefined();
  });
});

describe("MessageList background-task layout", () => {
  it("groups parallel receipts into one tight row and omits an empty processing row", () => {
    const { container } = renderList([
      { id: "h1", type: "human", content: "Launch two workers" },
      {
        id: "ai-1",
        type: "ai",
        content: "",
        tool_calls: [
          { id: "c1", name: "start_background_task", args: {} },
          { id: "c2", name: "start_background_task", args: {} },
        ],
      },
      receipt("t1", "c1", "task-1", "Worker A"),
      receipt("t2", "c2", "task-2", "Worker B"),
      { id: "ai-2", type: "ai", content: "Both workers started." },
    ] as Message[]);

    // Only human, the single coalesced receipt group, and the final assistant
    // reply should occupy top-level gap-8 rows; the empty processing group is
    // omitted so it adds neither a border box nor an extra 32px gap.
    const rows = container.querySelectorAll("[data-message-group-index]");
    expect(rows).toHaveLength(3);
    expect(screen.queryByTestId("processing-group")).toBeNull();

    const receiptRow = rows[1]!;
    expect(receiptRow.textContent).toContain("Worker A");
    expect(receiptRow.textContent).toContain("Worker B");
  });

  it("keeps the processing row when narration accompanies background-task calls", () => {
    const { container } = renderList([
      { id: "h1", type: "human", content: "Launch two workers" },
      {
        id: "ai-1",
        type: "ai",
        content: "Dispatching both workers now.",
        tool_calls: [
          { id: "c1", name: "start_background_task", args: {} },
          { id: "c2", name: "start_background_task", args: {} },
        ],
      },
      receipt("t1", "c1", "task-1", "Worker A"),
      receipt("t2", "c2", "task-2", "Worker B"),
      { id: "ai-2", type: "ai", content: "Both workers started." },
    ] as Message[]);

    const rows = container.querySelectorAll("[data-message-group-index]");
    expect(rows).toHaveLength(4);
    expect(screen.getByTestId("processing-group")).toBeDefined();
  });
});
