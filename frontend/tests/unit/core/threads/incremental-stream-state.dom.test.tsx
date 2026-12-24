import type { Message } from "@langchain/langgraph-sdk";
import { expect, rs, test } from "@rstest/core";
import {
  focusManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";

import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { selectHeaderTokenUsage } from "@/core/messages/usage";
import { DEFAULT_LOCAL_SETTINGS } from "@/core/settings/local";
import {
  useActiveThreadTokenUsage,
  useThreadStream,
} from "@/core/threads/hooks";
import type { AgentThreadState, GoalState } from "@/core/threads/types";

type StreamOptions = {
  onUpdateEvent?: (
    data: unknown,
    options: {
      mutate: (
        update:
          | Partial<AgentThreadState>
          | ((previous: AgentThreadState) => Partial<AgentThreadState>),
      ) => void;
    },
  ) => void;
};

const streamMockState = rs.hoisted(() => {
  const existingMessage = {
    type: "ai",
    id: "message-1",
    content: "Already streamed",
  } as Message;
  return {
    existingMessage,
    options: undefined as StreamOptions | undefined,
    values: {
      title: "Before",
      messages: [existingMessage],
      artifacts: ["old.md"],
      todos: [{ content: "old", status: "pending" as const }],
      goal: null,
    } as AgentThreadState,
  };
});

const existingMessage = streamMockState.existingMessage;

test("active usage follows visibility and ignores late responses after switching or restarting", async () => {
  const client = new QueryClient();
  const requests: {
    signal: AbortSignal;
    reply: (total: number | null, status?: number) => void;
  }[] = [];
  rs.useFakeTimers({
    toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval"],
  });
  rs.stubGlobal(
    "fetch",
    (url: string, { signal }: RequestInit) =>
      new Promise<Response>((resolve) => {
        const threadId = url.split("/").at(-2);
        requests.push({
          signal: signal!,
          reply: (total, status = 200) =>
            resolve(
              Response.json(
                {
                  thread_id: threadId,
                  total_tokens: total,
                  total_input_tokens: total,
                  total_output_tokens: 0,
                },
                { status },
              ),
            ),
        });
      }),
  );
  const tick = async (ms = 1) => {
    await act(async () => {
      await rs.advanceTimersByTimeAsync(ms);
    });
  };
  const { result, rerender, unmount } = renderHook(
    ({ id, live }) => {
      const activeUsage = useActiveThreadTokenUsage(id, live);
      return selectHeaderTokenUsage({
        activeUsage,
        backendUsage: { inputTokens: 80, outputTokens: 20, totalTokens: 100 },
        messages: [],
      });
    },
    {
      initialProps: { id: "A", live: false },
      wrapper: ({ children }) =>
        createElement(QueryClientProvider, { client }, children),
    },
  );
  try {
    await tick(5000);
    expect(requests).toHaveLength(0);
    rerender({ id: "A", live: true });
    requests[0]!.reply(160);
    await tick();
    expect(result.current?.totalTokens).toBe(160);
    focusManager.setFocused(false);
    await tick(10000);
    expect(requests).toHaveLength(1);
    focusManager.setFocused(true);
    await tick();
    expect(requests).toHaveLength(2);
    rerender({ id: "B", live: true });
    expect(requests[1]!.signal.aborted).toBe(true);
    expect(result.current?.totalTokens).toBe(100);
    requests[2]!.reply(230);
    await tick();
    expect(result.current?.totalTokens).toBe(230);
    requests[1]!.reply(999);
    await tick();
    expect(result.current?.totalTokens).toBe(230);
    await tick(5000);
    rerender({ id: "B", live: false });
    rerender({ id: "B", live: true });
    expect(result.current?.totalTokens).toBe(100);
    requests[4]!.reply(310);
    await tick();
    requests[3]!.reply(888);
    await tick();
    expect(result.current?.totalTokens).toBe(310);
    for (const [total, status] of [
      [null, 500],
      [null, 200],
      [0, 200],
      [320, 200],
    ] as const) {
      await tick(5000);
      requests.at(-1)!.reply(total, status);
      await tick();
      expect(result.current?.totalTokens).toBe(total ?? 100);
    }
    rerender({ id: "B", live: false });
    const count = requests.length;
    await tick(10000);
    expect(requests).toHaveLength(count);
    expect(result.current?.totalTokens).toBe(100);
  } finally {
    unmount();
    client.clear();
    focusManager.setFocused(undefined);
    rs.unstubAllGlobals();
    rs.useRealTimers();
  }
});

rs.mock("@langchain/langgraph-sdk/react", () => ({
  useStream: (options: StreamOptions) => {
    streamMockState.options = options;
    return {
      isLoading: true,
      messages: streamMockState.values.messages,
      stop: async () => undefined,
      submit: async () => undefined,
      values: streamMockState.values,
    };
  },
}));

test("updates rendered thread state without receiving a values frame", async () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(
      QueryClientProvider,
      { client: queryClient },
      createElement(
        I18nContext.Provider,
        {
          value: {
            locale: "en-US",
            setLocale: () => undefined,
            t: enUS,
          },
        },
        children,
      ),
    );
  const { rerender, result } = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        isMock: true,
        threadId: "thread-1",
      }),
    { wrapper },
  );

  const goal = {
    objective: "Finish the report",
    status: "active",
    created_at: "2026-09-02T00:00:00Z",
    updated_at: "2026-09-02T00:01:00Z",
    continuation_count: 1,
    max_continuations: 8,
    no_progress_count: 0,
  } as GoalState;
  const toolArtifacts = [
    {
      handle: "art_12345678",
      tool_name: "make_report",
      tool_call_id: "call-1",
      call_index: 0,
      artifact_type: "file",
      display_name: "report.csv",
      real_ref: "/mnt/user-data/outputs/report.csv",
    },
  ];
  const todos = [{ content: "Draft", status: "in_progress" as const }];

  act(() => {
    streamMockState.options?.onUpdateEvent?.(
      { agent: { messages: [existingMessage], summary_text: "internal" } },
      {
        mutate() {
          throw new Error("irrelevant updates must not mutate thread values");
        },
      },
    );
  });

  act(() => {
    streamMockState.options?.onUpdateEvent?.(
      {
        agent: {
          artifacts: ["report.md"],
          tool_artifacts: toolArtifacts,
          goal,
          // The same message also arrives through messages-tuple. The update
          // path must not apply it a second time.
          messages: [existingMessage],
          title: "After",
          todos,
        },
      },
      {
        mutate(update) {
          const patch =
            typeof update === "function"
              ? update(streamMockState.values)
              : update;
          streamMockState.values = { ...streamMockState.values, ...patch };
        },
      },
    );
    rerender();
  });

  expect(result.current.thread.values).toMatchObject({
    artifacts: ["old.md", "report.md"],
    tool_artifacts: toolArtifacts,
    goal,
    title: "After",
    todos,
  });
  expect(result.current.thread.messages).toEqual([existingMessage]);
});
