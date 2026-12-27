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
import { useSubagentBatches } from "@/core/subagent-batches/hooks";
import {
  STOP_THREAD_FINALIZATION_REFETCH_DELAY_MS,
  useActiveThreadTokenUsage,
  useThreadStream,
  useThreadTokenUsage,
} from "@/core/threads/hooks";
import { threadTokenUsageToTokenUsage } from "@/core/threads/token-usage";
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

test("slow header and settled reads advance while batch counts keep changing", async () => {
  const client = new QueryClient();
  let batchReads = 0;
  let activeReads = 0;
  const aborted: string[] = [];
  rs.useFakeTimers({
    toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval"],
  });
  rs.stubGlobal("fetch", async (url: string, { signal }: RequestInit) => {
    if (url.includes("/subagent-batches")) {
      const succeeded = batchReads++;
      return Response.json([
        {
          id: "batch",
          status: succeeded < 10 ? "running" : "completed",
          counts: { succeeded, running: 10 - succeeded },
        },
      ]);
    }
    const active = url.endsWith("?include_active=true");
    const completed = Math.max(0, batchReads - 1);
    if (active) activeReads++;
    const total = active ? (activeReads === 1 ? 137 : 160) : 100 + completed;
    if (completed > 0) {
      signal?.addEventListener("abort", () => aborted.push(url));
      await new Promise((resolve) => setTimeout(resolve, 2600));
    }
    return Response.json({
      thread_id: "A",
      total_tokens: total,
      total_input_tokens: total - 7,
      total_output_tokens: 7,
    });
  });
  const { result, unmount } = renderHook(
    () => {
      const settled = useThreadTokenUsage("A");
      const batches = useSubagentBatches("A");
      const activeUsage = useActiveThreadTokenUsage("A", true);
      return {
        count: batches.data?.[0]?.counts.succeeded,
        settled: settled.data?.total_tokens,
        header: selectHeaderTokenUsage({
          activeUsage,
          backendUsage: threadTokenUsageToTokenUsage(settled.data),
          messages: [],
        })?.totalTokens,
      };
    },
    {
      wrapper: ({ children }) =>
        createElement(QueryClientProvider, { client }, children),
    },
  );
  const tick = async (ms: number) => {
    await act(async () => {
      await rs.advanceTimersByTimeAsync(ms);
    });
  };
  try {
    await tick(10);
    expect(result.current).toEqual({ count: 0, settled: 100, header: 137 });
    // Flush each batch effect before the next poll. A single clock jump
    // would collapse the invalidations into one React commit.
    for (let i = 0; i < 8; i++) await tick(2000);
    expect(result.current.count).toBe(8);
    expect(result.current.header).toBe(160);
    expect(activeReads).toBe(3);
    expect(result.current.settled).toBeGreaterThan(100);
    expect(aborted).toEqual([]);
    await tick(2000);
    await tick(2000);
    expect(result.current.count).toBe(10);
    // The final item finished during a read. No further counts will change.
    await tick(3000);
    await tick(3000);
    expect(result.current.settled).toBe(110);
    expect(aborted).toEqual([]);
  } finally {
    unmount();
    client.clear();
    rs.unstubAllGlobals();
    rs.useRealTimers();
  }
});

test("disabled run tracking preserves visible usage while a tracked zero replaces it", async () => {
  const client = new QueryClient();
  const messages = [
    {
      type: "ai",
      content: "Previous reply",
      usage_metadata: { input_tokens: 57, output_tokens: 11, total_tokens: 68 },
    },
  ] as Message[];
  let tracked = true;
  let total = 0;
  rs.useFakeTimers({
    toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval"],
  });
  rs.stubGlobal("fetch", async () =>
    Response.json({
      thread_id: "A",
      active_usage_tracked: tracked,
      total_tokens: total,
      total_input_tokens: total,
      total_output_tokens: 0,
    }),
  );
  const { result, unmount } = renderHook(
    () =>
      selectHeaderTokenUsage({
        activeUsage: useActiveThreadTokenUsage("A", true),
        backendUsage: { inputTokens: 0, outputTokens: 0, totalTokens: 0 },
        messages,
      })?.totalTokens,
    {
      wrapper: ({ children }) =>
        createElement(QueryClientProvider, { client }, children),
    },
  );
  try {
    const tick = async (ms: number) => {
      await act(async () => {
        await rs.advanceTimersByTimeAsync(ms);
      });
    };
    await tick(10);
    expect(result.current).toBe(0);
    tracked = false;
    await tick(5000);
    expect(result.current).toBe(68);
    // A thread can still have usage recorded before tracking was disabled.
    total = 42;
    await tick(5000);
    expect(result.current).toBe(68);
    tracked = true;
    await tick(5000);
    expect(result.current).toBe(42);
  } finally {
    unmount();
    client.clear();
    rs.unstubAllGlobals();
    rs.useRealTimers();
  }
});

function mockUsageRequests() {
  const requests: {
    active: boolean;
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
          active: url.endsWith("?include_active=true"),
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
  return { requests, tick };
}

test("stream end refreshes a pending first settled read without cached usage", async () => {
  const client = new QueryClient();
  const { requests, tick } = mockUsageRequests();
  const { result, rerender, unmount } = renderHook(
    (live: boolean) => {
      const settled = useThreadTokenUsage("A");
      const active = useActiveThreadTokenUsage("A", live);
      return active?.totalTokens ?? settled.data?.total_tokens;
    },
    {
      initialProps: true,
      wrapper: ({ children }) =>
        createElement(QueryClientProvider, { client }, children),
    },
  );
  try {
    const first = requests.find((request) => !request.active)!;
    requests.find((request) => request.active)!.reply(33);
    await tick();
    expect(result.current).toBe(33);

    rerender(false);
    await tick(STOP_THREAD_FINALIZATION_REFETCH_DELAY_MS - 1);
    expect(requests).toHaveLength(2);
    expect(first.signal.aborted).toBe(false);

    // With no cached data, a plain refetch would reuse the old promise.
    await tick();
    expect(requests).toHaveLength(3);
    expect(first.signal.aborted).toBe(true);
    expect(requests[2]!.active).toBe(false);
    requests[2]!.reply(48);
    await tick();
    expect(result.current).toBe(48);
    first.reply(17);
    await tick();
    expect(result.current).toBe(48);
  } finally {
    unmount();
    client.clear();
    rs.unstubAllGlobals();
    rs.useRealTimers();
  }
});

test("active usage follows visibility and ignores late responses after switching or restarting", async () => {
  const client = new QueryClient();
  const { requests, tick } = mockUsageRequests();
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
