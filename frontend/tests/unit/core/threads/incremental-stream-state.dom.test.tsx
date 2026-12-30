import type { Message } from "@langchain/langgraph-sdk";
import { expect, onTestFinished, rs, test } from "@rstest/core";
import {
  focusManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, fireEvent, render, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";

import { TokenUsageIndicator } from "@/components/workspace/token-usage-indicator";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { selectHeaderTokenUsage } from "@/core/messages/usage";
import { DEFAULT_LOCAL_SETTINGS } from "@/core/settings/local";
import { useSubagentBatches } from "@/core/subagent-batches/hooks";
import {
  STOP_THREAD_FINALIZATION_REFETCH_DELAY_MS,
  invalidateStoppedThreadCaches,
  refreshUsageAfterCompaction,
  stopThreadAndInvalidateCaches,
  useActiveThreadTokenUsage,
  useThreadStream,
  useThreadTokenUsage,
} from "@/core/threads/hooks";
import {
  threadTokenUsageQueryKey,
  threadTokenUsageToTokenUsage,
} from "@/core/threads/token-usage";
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

function mockUsageRequests() {
  const requests: {
    active: boolean;
    signal: AbortSignal;
    reply: (
      total: number | null,
      status?: number,
      tracked?: boolean,
      owner?: string,
      runs?: number,
      percentage?: number,
    ) => void;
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
          reply: (
            total,
            status = 200,
            tracked,
            owner = threadId,
            runs = 1,
            percentage?: number,
          ) =>
            resolve(
              Response.json(
                {
                  thread_id: owner,
                  total_runs: runs,
                  context_usage: percentage == null ? null : { percentage },
                  active_usage_tracked: tracked,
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

function mountUsage(show = true) {
  const client = new QueryClient();
  const { requests, tick } = mockUsageRequests();
  const queryKey = threadTokenUsageQueryKey("A");
  const reads = () => requests.filter((r) => !r.active);
  const latest = () => reads().at(-1)!;
  const message = (total: number) =>
    ({
      type: "ai",
      content: "Reply",
      usage_metadata: {
        input_tokens: total,
        output_tokens: 0,
        total_tokens: total,
      },
    }) as Message;
  const messages = [message(68)];
  let pending = 11;
  let refetch: ReturnType<typeof useThreadTokenUsage>["refetch"];
  let instance = 0;
  let threadId = "A";
  function Header({ live, visible }: { live: boolean; visible: boolean }) {
    const settled = useThreadTokenUsage(threadId);
    refetch = settled.refetch;
    return (
      <TokenUsageIndicator
        enabled
        key={instance}
        threadId={threadId}
        isStreamActive={live}
        messages={messages}
        pendingMessages={live ? [message(pending)] : []}
        backendUsage={threadTokenUsageToTokenUsage(settled.data)}
        preferences={{ headerTotal: visible, inlineMode: "off" }}
        onPreferencesChange={() => undefined}
      />
    );
  }
  const header = (live: boolean, visible = true) => (
    <Header live={live} visible={visible} />
  );
  const { getByRole, rerender, unmount } = render(header(true, show), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>
        <I18nContext.Provider
          value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
        >
          {children}
        </I18nContext.Provider>
      </QueryClientProvider>
    ),
  });
  const update = (live: boolean, visible = true) =>
    rerender(header(live, visible));
  onTestFinished(() => {
    unmount();
    client.clear();
    rs.unstubAllGlobals();
    rs.useRealTimers();
  });
  const delay = STOP_THREAD_FINALIZATION_REFETCH_DELAY_MS;
  return {
    client,
    queryKey,
    requests,
    reads,
    latest,
    tick,
    update,
    unmount,
    delay,
    setPending: (value: number) => {
      pending = value;
      update(true);
    },
    remount: (live = false) => {
      instance++;
      update(live);
    },
    switchTo: (id: string) => {
      threadId = id;
      update(false);
    },
    first: latest(),
    refetch: () => refetch(),
    active: () => requests.filter((r) => r.active).at(-1)!,
    check: (total: number | string) =>
      expect(getByRole("button").textContent).toBe("Tokens" + total),
    checkMenu: async (total: number) => {
      fireEvent.keyDown(getByRole("button"), { key: "Enter", code: "Enter" });
      await tick(10);
      const counters = getByRole("menu").querySelectorAll(".font-mono");
      expect(Array.from(counters, (node) => node.textContent)).toEqual([
        String(total),
        "0",
        String(total),
      ]);
    },
    stop: () => stopThreadAndInvalidateCaches(client, () => undefined, "A"),
    notify: () => invalidateStoppedThreadCaches(client, "A"),
    finish: async () => {
      const before = latest();
      update(false);
      await tick(delay);
      expect(latest()).not.toBe(before);
      return latest();
    },
  };
}

test("disabled run tracking preserves visible usage while a tracked zero replaces it", async () => {
  const view = mountUsage();
  view.first.reply(0);
  view.active().reply(0, 200, true);
  await view.tick();
  view.check(0);
  await view.tick(5000);
  view.active().reply(0, 200, false);
  await view.tick();
  view.check(68);
  await view.tick(5000);
  view.active().reply(42, 200, false);
  await view.tick();
  view.check(68);
  view.notify();
  view.latest().reply(42);
  await view.tick();
  view.check(53);
  await view.tick(5000);
  view.active().reply(42, 200, true);
  await view.tick();
  view.check(42);
  await view.tick(5000);
  view.notify();
  view.latest().reply(100);
  view.setPending(13);
  view.active().reply(null, 503);
  await view.tick();
  view.check(113);
});

test.each(["before", "after", "throughout"])(
  "settles a polled stream when the header is hidden %s stream completion",
  async (when) => {
    const polled = when !== "throughout";
    const view = mountUsage(polled);
    view.first.reply(100);
    if (polled) view.active().reply(160);
    await view.tick();
    view.check(polled ? 160 : "Off");
    if (when === "before") {
      view.update(true, false);
      await view.tick(5000);
      expect(view.requests).toHaveLength(2);
    }
    view.update(false, when === "after");
    await view.tick(500);
    if (when === "after") {
      view.update(false, false);
      view.update(false);
    }
    await view.tick(view.delay - 500);
    expect(view.requests).toHaveLength(polled ? 3 : 1);
    if (polled) view.latest().reply(144);
    await view.tick();
    view.update(false);
    view.check(polled ? 144 : 100);
  },
);

test.each(["tracked", "untracked", "poll error"])(
  "settled zero after %s",
  async (mode) => {
    const tracked = mode !== "untracked";
    const view = mountUsage();
    view.first.reply(100);
    view.active().reply(160, 200, tracked);
    await view.tick();
    view.check(tracked ? 160 : 111);
    if (mode === "poll error") {
      await view.tick(5000);
      view.active().reply(null, 503);
      await view.tick();
      view.check(111);
    }
    const final = await view.finish();
    final.reply(0);
    await view.tick();
    view.check(tracked ? 0 : 68);
  },
);

test.each(["stop first", "stream end first", "no polling"])(
  "Stop and stream end share one final usage read (%s)",
  async (order) => {
    const view = mountUsage(order !== "no polling");
    view.first.reply(100);
    await view.tick();
    if (order === "stream end first") view.update(false);
    await view.stop();
    if (order !== "stream end first")
      view.update(false, order !== "no polling");
    view.latest().reply(100);
    await view.tick(view.delay);
    expect(view.reads()).toHaveLength(3);
    expect(view.latest().signal.aborted).toBe(false);
    view.latest().reply(144);
    await view.tick();
    view.update(false);
    view.check(144);
  },
);

test("stream end refreshes a pending first settled read without cached usage", async () => {
  const view = mountUsage();
  view.active().reply(33);
  await view.tick();
  view.check(33);
  view.notify();
  view.update(false);
  await view.tick(view.delay - 1);
  expect(view.requests).toHaveLength(2);
  await view.tick();
  expect(view.reads()).toHaveLength(2);
  expect(view.first.signal.aborted).toBe(false);
  view.latest().reply(48);
  await view.tick();
  view.check(48);
  expect(view.first.signal.aborted).toBe(true);
  view.first.reply(17);
  await view.tick();
  view.check(48);
});

test.each(["cold", "before", "after"])(
  "a failed final refresh preserves a successful ordinary read (%s)",
  async (order) => {
    const view = mountUsage();
    if (order !== "cold") view.first.reply(100);
    view.active().reply(160);
    await view.tick();
    view.check(160);
    view.notify();
    const first = view.latest();
    if (order === "before") first.reply(144);
    const delayed = await view.finish();
    delayed.reply(null, 503);
    await view.tick();
    expect(first.signal.aborted).toBe(false);
    if (order !== "before") first.reply(order === "cold" ? 58 : 144);
    await view.tick();
    view.check(order === "cold" ? 58 : 144);
  },
);

test.each(["early", "late", "stop", "newer"])(
  "another completion signal preserves the latest successful read (%s)",
  async (order) => {
    const view = mountUsage();
    view.first.reply(100);
    await view.tick();
    const pending = await view.finish();
    if (order === "early") {
      pending.reply(144);
      await view.tick();
      view.check(144);
    }
    if (order === "stop") await view.stop();
    else view.notify();
    expect(view.latest()).not.toBe(pending);
    view.latest().reply(91, order === "newer" ? 200 : 503);
    await view.tick();
    if (order !== "early") pending.reply(144);
    await view.tick();
    if (order === "stop") {
      await view.tick(view.delay);
      view.latest().reply(null, 503);
      await view.tick();
    }
    view.check(order === "newer" ? 91 : 144);
  },
);

test.each(["current", "foreign", "detached", "unavailable", "replaced"])(
  "a final read respects the current query (%s)",
  async (state) => {
    const view = mountUsage();
    const next = await view.finish();
    view.first.reply(144);
    await view.tick();
    view.check(144);
    if (state === "detached") view.unmount();
    if (state === "replaced") {
      view.client.removeQueries({ queryKey: view.queryKey });
      view.client.setQueryData(view.queryKey, { total_tokens: 88 });
    }
    next.reply(
      171,
      state === "unavailable" ? 403 : 200,
      undefined,
      state === "foreign" ? "B" : "A",
    );
    await view.tick();
    if (state === "unavailable")
      expect(view.client.getQueryData(view.queryKey)).toBeNull();
    else
      expect(view.client.getQueryData(view.queryKey)).toMatchObject({
        total_tokens:
          state === "replaced" ? 88 : state === "current" ? 171 : 144,
      });
    if (state === "detached" || state === "replaced")
      expect(next.signal.aborted).toBe(true);
  },
);

test.each(["before", "during", "after"])(
  "delayed replies across consecutive turns (%s)",
  async (order) => {
    const view = mountUsage();
    const first = await view.finish();
    if (order === "before") {
      first.reply(171);
      await view.tick();
      view.check(171);
    }
    view.update(true);
    const second = await view.finish();
    if (order === "during") {
      first.reply(171);
      await view.tick();
      view.check(171);
    }
    second.reply(219);
    await view.tick();
    view.check(219);
    if (order === "after") first.reply(171);
    await view.tick();
    view.check(219);
  },
);

test.each([
  [true, 200],
  [true, 503],
  [false, 200],
  [false, 503],
] as const)(
  "a newer ordinary read wins only on success (replies first: %s, status: %s)",
  async (first, status) => {
    const view = mountUsage();
    const correction = await view.finish();
    view.first.reply(144);
    await view.tick();
    view.check(144);
    void view.client.invalidateQueries({ queryKey: view.queryKey });
    const newer = view.latest();
    if (first) {
      newer.reply(192, status);
      await view.tick();
      view.check(status === 200 ? 192 : 144);
    }
    correction.reply(171);
    await view.tick();
    if (!first) {
      view.check(171);
      expect(newer.signal.aborted).toBe(false);
      newer.reply(192, status);
      await view.tick();
    }
    view.check(status === 200 ? 192 : 171);
  },
);

test.each(["early", "late", "newer"])(
  "opening the context ring preserves a successful settlement (%s)",
  async (order) => {
    const view = mountUsage();
    view.first.reply(100);
    await view.tick();
    const final = await view.finish();
    if (order === "early") {
      final.reply(144);
      await view.tick();
    }
    void view.refetch();
    expect(view.latest()).not.toBe(final);
    view.latest().reply(192, order === "newer" ? 200 : 503);
    await view.tick();
    if (order !== "early") final.reply(144);
    await view.tick();
    view.check(order === "newer" ? 192 : 144);
  },
);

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

test.each([
  ["failed", 68],
  ["late history", 68],
  ["foreign", 68],
  ["immediate", 0],
  ["delayed", 0],
  ["manual", 0],
] as const)(
  "only a current settlement confirms a cached zero (%s)",
  async (source, total) => {
    const view = mountUsage();
    view.first.reply(0);
    view.active().reply(160, 200, true);
    await view.tick();
    view.check(160);
    if (source === "late history") void view.refetch();
    const prior = view.latest();
    if (source === "delayed") await view.stop();
    else view.notify();
    const immediate = view.latest();
    expect(immediate).not.toBe(prior);
    immediate.reply(0, source === "immediate" ? 200 : 503);
    await view.tick();
    const final = await view.finish();
    view.check(source === "immediate" ? 0 : 68);
    if (source === "foreign") final.reply(0, 200, undefined, "B");
    else final.reply(0, source === "delayed" ? 200 : 503);
    await view.tick();
    if (source === "late history") prior.reply(0);
    if (source === "manual") {
      void view.refetch();
      view.latest().reply(0);
    }
    await view.tick();
    view.check(total);
    await view.checkMenu(total);
  },
);

test.each([
  [1, 0, 68],
  [1, 1, 0],
  [3, 2, 68],
  [3, 3, 0],
  [3, 4, 0],
] as const)(
  "Stop after %i observed runs with %i settled runs shows %i even if the follow-up fails",
  async (active, settled, expected) => {
    const view = mountUsage();
    view.first.reply(0, 200, undefined, "A", active - 1);
    view.active().reply(160, 200, true, "A", active);
    await view.tick();
    view.check(160);
    await view.stop();
    view.update(false);
    view.latest().reply(0, 200, undefined, "A", settled);
    await view.tick();
    view.check(expected);
    await view.tick(view.delay);
    expect(view.reads()).toHaveLength(3);
    view.latest().reply(null, 503);
    await view.tick();
    view.check(expected);
    await view.checkMenu(expected);
  },
);

test.each([true, false])(
  "zero follows the query across remount and navigation (tracked=%s)",
  async (tracked) => {
    const view = mountUsage();
    view.first.reply(0, 200, undefined, "A", 0);
    view.active().reply(160, 200, tracked);
    await view.tick();
    const final = await view.finish();
    final.reply(0);
    await view.tick();
    const expected = tracked ? 0 : 68;
    view.check(expected);
    const cached = view.client.getQueryData(view.queryKey);
    view.remount();
    expect(view.client.getQueryData(view.queryKey)).toBe(cached);
    expect(view.latest()).toBe(final);
    view.check(expected);
    view.switchTo("B");
    view.latest().reply(0);
    await view.tick();
    view.check(68);
    view.switchTo("A");
    view.check(expected);
    view.latest().reply(0);
    await view.tick();
    view.check(expected);
    await view.checkMenu(expected);
    view.remount();
    view.update(true);
    view.active().reply(null, 503);
    await view.tick();
    (await view.finish()).reply(0);
    await view.tick();
    view.check(68);
  },
);

test.each([
  ["navigation", true, 1, 0],
  ["navigation", true, 2, 68],
  ["manual", true, 1, 0],
  ["manual", false, 1, 68],
  ["manual", true, 2, 68],
  ["positive", true, 2, 68],
] as const)(
  "a settled turn scopes zero on %s (tracked=%s, runs=%i)",
  async (route, tracked, runs, expected) => {
    const view = mountUsage();
    view.first.reply(0, 200, undefined, "A", 0);
    view.active().reply(160, 200, tracked);
    await view.tick();
    (await view.finish()).reply(0);
    await view.tick();
    view.check(tracked ? 0 : 68);
    if (route === "navigation") {
      view.switchTo("B");
      view.latest().reply(0, 200, undefined, "B");
      await view.tick();
      view.check(68);
      view.switchTo("A");
    } else {
      void view.refetch();
    }
    if (route === "positive") {
      view.latest().reply(48, 200, undefined, "A", runs);
      await view.tick();
      view.check(48);
      void view.refetch();
    }
    view.latest().reply(0, 200, undefined, "A", runs);
    await view.tick();
    view.check(expected);
    view.remount();
    void view.refetch();
    view.latest().reply(0, 200, undefined, "A", runs);
    await view.tick();
    view.check(expected);
    await view.checkMenu(expected);
  },
);

test("a failed poll on a remounted indicator keeps this turn's tracking", async () => {
  const view = mountUsage();
  view.first.reply(0);
  view.active().reply(160);
  await view.tick();
  view.check(160);
  view.remount(true);
  view.active().reply(null, 503);
  await view.tick();
  view.check(68);
  (await view.finish()).reply(0);
  await view.tick();
  view.check(0);
});

test("a partial zero can be confirmed later, even after remounting", async () => {
  const view = mountUsage();
  view.first.reply(0);
  view.active().reply(160, 200, true, "A", 3);
  await view.tick();
  view.notify();
  view.update(false);
  view.latest().reply(0, 200, undefined, "A", 2);
  await view.tick();
  view.check(68);
  view.remount();
  const before = view.latest();
  await view.tick(view.delay);
  expect(view.latest()).not.toBe(before);
  view.latest().reply(0, 200, undefined, "A", 3);
  await view.tick();
  view.remount();
  view.check(0);
  await view.checkMenu(0);
});

test.each([
  "partial",
  "failed",
  "streaming",
  "before deadline",
  "same page",
  "untracked",
])("unconfirmed tracking belongs to the observed page (%s)", async (mode) => {
  const view = mountUsage();
  view.first.reply(0, 200, undefined, "A", 0);
  view.active().reply(0, 200, mode !== "untracked");
  await view.tick();
  if (mode !== "streaming") {
    view.notify();
    view.update(false);
    const status = mode === "failed" ? 503 : 200;
    view.latest().reply(0, status);
    await view.tick();
    if (mode !== "before deadline") {
      await view.tick(view.delay);
      view.latest().reply(0, status);
      await view.tick();
    }
    view.check(68);
  }
  if (mode === "same page" || mode === "untracked") {
    view.remount();
    void view.refetch();
  } else {
    view.switchTo("B");
    view.latest().reply(0);
    await view.tick();
    view.switchTo("A");
  }
  const read = view.latest();
  read.reply(0, 200, undefined, "A", 2);
  await view.tick(view.delay);
  const expected = mode === "same page" ? 0 : 68;
  view.check(expected);
  await view.checkMenu(expected);
  expect(view.latest()).toBe(read);
});

test.each([2, 3])(
  "a smaller manual read cannot erase settled history (%i runs)",
  async (runs) => {
    const view = mountUsage(false);
    view.update(false);
    view.first.reply(0, 200, undefined, "A", 2);
    await view.tick();
    void view.refetch();
    view.latest().reply(0, 200, undefined, "A", 1);
    await view.tick();
    view.update(true);
    view.active().reply(0, 200, true, "A", 2);
    await view.tick();
    (await view.finish()).reply(0, 200, undefined, "A", runs);
    await view.tick();
    view.check(runs === 2 ? 68 : 0);
    await view.checkMenu(runs === 2 ? 68 : 0);
  },
);

test.each(["pending", "smaller", "progress", "navigation"])(
  "a partial zero advances the next turn's baseline (%s)",
  async (mode) => {
    const view = mountUsage();
    view.first.reply(0, 200, undefined, "A", 0);
    view.active().reply(0, 200, true);
    await view.tick();
    view.notify();
    view.update(false);
    view.latest().reply(0);
    await view.tick(view.delay);
    view.latest().reply(0, 200, undefined, "A", mode === "smaller" ? 0 : 1);
    await view.tick();
    view.check(68);
    if (mode === "navigation") {
      view.switchTo("B");
      view.switchTo("A");
      view.latest().reply(null, 503);
      await view.tick();
    }
    view.update(true);
    const runs = mode === "progress" ? 2 : 1;
    view.active().reply(0, 200, true, "A", runs);
    await view.tick();
    await view.stop();
    view.update(false);
    view.latest().reply(0, 200, undefined, "A", runs);
    await view.tick();
    const expected = runs === 2 ? 0 : 68;
    view.check(expected);
    await view.tick(view.delay);
    view.latest().reply(null, 503);
    await view.tick();
    view.check(expected);
    await view.checkMenu(expected);
  },
);

test.each([
  ["same", 1, 68],
  ["same", 2, 0],
  ["foreign", 1, 0],
  ["evicted", 1, 0],
] as const)(
  "a stopped run settling during a restart cannot prove the new turn (%s, %i runs)",
  async (source, runs, expected) => {
    const view = mountUsage();
    view.first.reply(0, 200, undefined, "A", 0);
    view.active().reply(0, 200, true, source === "foreign" ? "B" : "A", 1);
    await view.tick();
    await view.stop();
    view.update(false);
    view.latest().reply(0, 200, undefined, "A", 0);
    await view.tick(500);
    if (source === "evicted") {
      view.switchTo("B");
      view.client.removeQueries({ queryKey: view.queryKey });
      view.switchTo("A");
      view.latest().reply(0, 200, undefined, "A", 0);
      await view.tick();
    }
    view.update(true);
    view.active().reply(0, 200, true, "A", 1);
    await view.tick(view.delay - 500);
    if (source !== "evicted") {
      expect(view.reads()).toHaveLength(3);
      view.latest().reply(0, 200, undefined, "A", 1);
      await view.tick();
    }
    await view.stop();
    view.update(false);
    view.latest().reply(0, 200, undefined, "A", runs);
    await view.tick(view.delay);
    view.latest().reply(null, 503);
    await view.tick();
    view.check(expected);
    await view.checkMenu(expected);
  },
);

test.each(["off", "live", "EOF first", "next EOF"])(
  "a Stop follow-up survives an immediate restart (%s)",
  async (mode) => {
    const visible = mode !== "off";
    const view = mountUsage(visible);
    view.first.reply(100);
    await view.tick();
    if (mode === "EOF first") view.update(false);
    await view.stop();
    view.update(false, visible);
    view.latest().reply(100);
    await view.tick(500);
    view.update(true, visible);
    if (visible) view.check(111);
    if (mode === "next EOF") view.update(false);
    await view.tick(view.delay - 501);
    expect(view.reads()).toHaveLength(2);
    await view.tick();
    expect(view.reads()).toHaveLength(3);
    view.latest().reply(144);
    await view.tick();
    const expected = mode === "next EOF" ? 144 : 155;
    if (visible) view.check(expected);
    await view.checkMenu(expected);
    await view.tick(500);
    expect(view.reads()).toHaveLength(mode === "next EOF" ? 4 : 3);
  },
);

test.each(["leave", "restart"] as const)(
  "retiring a settled view before the deadline cancels the refresh (%s)",
  async (action) => {
    const view = mountUsage();
    view.first.reply(0);
    view.active().reply(160);
    await view.tick();
    view.update(false);
    if (action === "leave") view.unmount();
    else view.update(true);
    await view.tick(view.delay);
    expect(view.reads()).toHaveLength(1);
  },
);

test("a late zero from the previous turn cannot settle the next one", async () => {
  const view = mountUsage();
  view.first.reply(0);
  view.active().reply(160);
  await view.tick();
  const previous = await view.finish();
  view.update(true);
  view.active().reply(208);
  await view.tick();
  view.check(208);
  view.notify();
  view.latest().reply(null, 503);
  const final = await view.finish();
  final.reply(null, 503);
  previous.reply(0);
  await view.tick();
  view.check(68);
});

test.each([
  ["pending", 1, 1, 68],
  ["pending then settled", 1, 2, 0],
  ["running", 2, 2, 0],
  ["partial", 2, 1, 68],
  ["foreign", 2, 2, 0],
  ["missing", 2, 2, 0],
  ["disabled", 2, 2, 68],
  ["smaller poll", 2, 1, 68],
  ["smaller refresh", 2, 2, 0],
] as const)(
  "qualifies a zero against this turn's history (%s)",
  async (mode, live, settled, expected) => {
    const view = mountUsage();
    view.first.reply(0, 200, undefined, "A", 1);
    view.update(false);
    await view.tick();
    view.update(true);
    view.active().reply(0, 200, true, "A", live);
    await view.tick();
    view.check(0);
    if (["foreign", "missing", "disabled", "smaller poll"].includes(mode)) {
      await view.tick(5000);
      view
        .active()
        .reply(
          0,
          mode === "missing" ? 404 : 200,
          mode !== "disabled",
          mode === "foreign" ? "B" : "A",
          mode === "smaller poll" ? 1 : 2,
        );
      await view.tick();
    }
    await view.stop();
    view.update(false);
    view.latest().reply(0, 200, undefined, "A", settled);
    await view.tick();
    view.check(expected);
    view.remount();
    await view.tick(view.delay);
    view.latest().reply(0, mode === "smaller refresh" ? 200 : 503);
    await view.tick();
    view.check(expected);
    await view.checkMenu(expected);
  },
);

test("a cold zero needs evidence of progress, even on a manual read", async () => {
  const view = mountUsage();
  view.active().reply(0, 200, true);
  await view.tick();
  const final = await view.finish();
  final.reply(0);
  await view.tick();
  view.check(68);
  void view.refetch();
  view.latest().reply(0, 200, undefined, "A", 2);
  await view.tick();
  view.check(0);
  view.update(true);
  view.active().reply(0, 200, true, "A", 2);
  await view.tick();
  (await view.finish()).reply(0, 200, undefined, "A", 2);
  await view.tick();
  view.check(68);
});

test.each([503, 200])(
  "a manual read can recover a stalled first load after HTTP %i",
  async (status) => {
    const view = mountUsage();
    view.active().reply(160);
    await view.tick();
    const delayed = await view.finish();
    delayed.reply(0, status, undefined, "A", 0);
    await view.tick();
    view.check(68);
    void view.refetch();
    expect(view.reads()).toHaveLength(3);
    view.latest().reply(0);
    await view.tick();
    view.check(0);
    expect(view.first.signal.aborted).toBe(true);
  },
);

test.each(["pending", "settled", "compacted"] as const)(
  "a partial zero can update context independently (%s)",
  async (mode) => {
    const view = mountUsage();
    view.first.reply(0);
    view.active().reply(160, 200, true, "A", 2);
    await view.tick();
    view.notify();
    const immediate = view.latest();
    if (mode !== "pending") {
      immediate.reply(0, 200, undefined, "A", 2, 25);
      await view.tick();
    }
    const delayed = await view.finish();
    if (mode === "compacted") {
      delayed.reply(null, 503);
      await view.tick();
      void refreshUsageAfterCompaction(view.client, "A", true);
    }
    view.latest().reply(0, 200, undefined, "A", 1, 12);
    await view.tick();
    view.check(mode === "pending" ? 68 : 0);
    if (mode === "pending") {
      expect(immediate.signal.aborted).toBe(false);
      immediate.reply(0, 200, undefined, "A", 2, 25);
      await view.tick();
      view.check(0);
    }
    expect(view.client.getQueryData(view.queryKey)).toMatchObject({
      total_runs: 2,
      context_usage: { percentage: 12 },
    });
  },
);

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

test.each([
  ["poll first", 2, 0],
  ["manual first", 2, 0],
  ["Stop", 2, 0],
  ["remount", 2, 0],
  ["pending", 1, 68],
] as const)(
  "a refresh during streaming cannot move the starting run count (%s)",
  async (mode, runs, expected) => {
    const view = mountUsage();
    view.first.reply(0, 200, undefined, "A", 1);
    view.update(false);
    await view.tick();
    view.update(true);
    void view.refetch();
    const manual = view.latest();
    const replyActive = () => view.active().reply(0, 200, true, "A", runs);
    if (mode === "poll first") {
      replyActive();
      await view.tick();
    }
    manual.reply(0, 200, undefined, "A", runs);
    await view.tick();
    if (mode === "remount") view.remount(true);
    if (mode !== "poll first") replyActive();
    await view.tick();
    view.check(0);
    if (mode === "Stop") await view.stop();
    else view.notify();
    view.update(false);
    view.latest().reply(0, 200, undefined, "A", runs);
    await view.tick();
    view.check(expected);
    await view.tick(view.delay);
    view.latest().reply(0, 200, undefined, "A", runs);
    await view.tick();
    view.check(expected);
    await view.checkMenu(expected);
    if (runs === 2) {
      view.remount();
      void view.refetch();
      view.latest().reply(0, 200, undefined, "A", 3);
      await view.tick();
      view.check(68);
    }
  },
);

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

test.each(["pending", "paid", "twice", "poll first", "EOF"])(
  "a restarted reply needs its own settled run (%s)",
  async (mode) => {
    const view = mountUsage(false);
    view.update(false);
    view.first.reply(0);
    await view.tick();
    const paid = mode === "paid";
    const previous = mode === "twice" ? 2 : 1;
    for (let i = 0; i < previous; i++) {
      view.update(true);
      view.active().reply(0, 200, true, "A", paid ? 2 : 1);
      await view.tick();
      await view.stop();
      view.update(false);
      view.latest().reply(0, 200, undefined, "A", paid ? 2 : 1);
      await view.tick(500);
    }

    view.update(true);
    const history = 1 + previous;
    view.active().reply(0, 200, true, "A", mode === "poll first" ? 1 : history);
    await view.tick(view.delay - 500);
    view.latest().reply(0, 200, undefined, "A", history);
    await view.tick();
    if (mode === "EOF") view.notify();
    else await view.stop();
    view.update(false);
    view.latest().reply(0, 200, undefined, "A", history + Number(paid));
    await view.tick();
    view.check(paid ? 0 : 68);
    await view.checkMenu(paid ? 0 : 68);
    view.remount();
    await view.tick(view.delay);
    view.latest().reply(0, paid ? 503 : 200, undefined, "A", history + 1);
    await view.tick();
    view.check(0);
    await view.checkMenu(0);
  },
);

test.each(["live", "queued", "rejected", "local", "early"])(
  "a deferred Stop keeps both turns' refreshes (%s)",
  async (mode) => {
    const view = mountUsage(false);
    view.update(false);
    view.first.reply(100);
    await view.tick();
    if (mode === "local") view.update(true);
    let release!: () => void;
    const stop = stopThreadAndInvalidateCaches(
      view.client,
      () =>
        new Promise<void>((resolve, reject) => {
          release = () =>
            mode === "rejected" ? reject(new Error("cancel")) : resolve();
        }),
      "A",
    );
    view.update(false);
    if (mode !== "early") view.update(true);
    const queued = mode === "queued";
    if (queued) view.update(false);
    await view.tick(100);
    expect(view.reads()).toHaveLength(1);
    release();
    if (mode === "rejected") await expect(stop).rejects.toThrow("cancel");
    else await stop;
    view.latest().reply(100);
    if (mode === "early") view.update(true);
    await view.tick(view.delay - 100);
    expect(view.reads()).toHaveLength(queued ? 3 : 2);
    if (queued) view.latest().reply(160);
    await view.tick(100);
    expect(view.reads()).toHaveLength(queued ? 4 : 3);
    view.latest().reply(queued ? 160 : 125);
    await view.tick();
    if (!queued) {
      view.update(false);
      view.check(125);
      await view.tick(view.delay);
      expect(view.reads()).toHaveLength(4);
      view.latest().reply(160);
      await view.tick();
    }
    view.check(160);
    await view.checkMenu(160);
  },
);

test.each(["equal", "smaller", "retired", "live first"])(
  "a cold restart accounts for a pending run once (%s)",
  async (mode) => {
    const view = mountUsage();
    if (mode === "live first") {
      view.active().reply(0, 200, true);
      await view.tick();
    }
    view.first.reply(0, 200, undefined, "A", mode === "smaller" ? 0 : 1);
    if (mode !== "live first") view.active().reply(0, 200, true);
    await view.tick();
    await view.stop();
    view.update(false);
    view.latest().reply(0);
    await view.tick(500);
    if (mode === "retired") {
      view.switchTo("B");
      view.switchTo("A");
      view.latest().reply(0);
      await view.tick();
    }
    view.update(true);
    view.active().reply(0, 200, true, "A", 2);
    await view.tick(1000);
    if (mode !== "retired") view.latest().reply(0, 200, undefined, "A", 2);
    await view.tick();
    await view.stop();
    view.update(false);
    view.latest().reply(0, 200, undefined, "A", 2);
    await view.tick();
    const pending = mode === "equal" || mode === "live first";
    view.check(pending ? 68 : 0);
    await view.tick(view.delay);
    view.latest().reply(0, pending ? 200 : 503, undefined, "A", 3);
    await view.tick();
    view.check(0);
    await view.checkMenu(0);
  },
);

test.each(["remount", "away", "return", "removed"])(
  "a pending Stop belongs to its page (%s)",
  async (mode) => {
    const view = mountUsage();
    view.first.reply(100);
    await view.tick();
    let release!: () => void;
    const job = stopThreadAndInvalidateCaches(
      view.client,
      () =>
        new Promise<void>((resolve) => {
          release = resolve;
        }),
      "A",
    );
    if (mode === "remount") view.remount(true);
    else {
      view.switchTo("B");
      if (mode === "removed")
        view.client.removeQueries({ queryKey: view.queryKey });
      if (mode !== "away") view.switchTo("A");
    }
    release();
    await job;
    if (mode === "away") view.switchTo("A");
    view.update(false);
    view.latest().reply(121);
    await view.tick();
    const before = view.reads().length;
    await view.tick(view.delay);
    expect(view.reads()).toHaveLength(before + Number(mode === "remount"));
    if (mode === "remount") view.latest().reply(144);
    await view.tick();
    view.check(mode === "remount" ? 144 : 121);
  },
);
