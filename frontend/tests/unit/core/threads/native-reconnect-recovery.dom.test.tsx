import type { Run } from "@langchain/langgraph-sdk";
import { afterEach, beforeEach, expect, rs, test } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";

import { getAPIClient, RunStreamEnded } from "@/core/api/api-client";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { DEFAULT_LOCAL_SETTINGS } from "@/core/settings/local";
import { useThreadStream, useThreadTokenUsage } from "@/core/threads/hooks";

// Drives the real SDK useStream (not a mock) so the test pins the SDK
// behavior the hook relies on: one same-tab reconnect from the lg:stream
// pointer, a pointer that survives a failed join, and an onFinish callback
// that runs inside the stream's try.

const clientMockState = rs.hoisted(() => ({
  getHistory: rs.fn(async () => [] as unknown[]),
  joinStream: rs.fn(),
  cancel: rs.fn(async (_threadId: string, _runId: string) => undefined),
  listRuns: rs.fn(async () => [] as Run[]),
}));

const toastMockState = rs.hoisted(() => ({ error: rs.fn() }));

rs.mock("sonner", () => ({
  toast: Object.assign(rs.fn(), { error: toastMockState.error }),
}));

rs.mock("@/core/api", () => ({
  getAPIClient: () => ({
    runs: {
      cancel: clientMockState.cancel,
      joinStream: clientMockState.joinStream,
      list: clientMockState.listRuns,
    },
    threads: {
      getHistory: clientMockState.getHistory,
      getState: async () => ({ values: {} }),
    },
  }),
}));

const ACTIVE_RUN = {
  run_id: "run-active",
  status: "running",
} as Run;

function createWrapper(queryClient: QueryClient) {
  return function NativeReconnectTestWrapper({
    children,
  }: {
    children: ReactNode;
  }) {
    return createElement(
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
  };
}

async function flushFrames() {
  for (let index = 0; index < 10; index += 1) {
    await act(async () => {
      await rs.advanceTimersByTimeAsync(0);
    });
  }
}

function renderThread(
  onFinish?: Parameters<typeof useThreadStream>[0]["onFinish"],
  cachedRuns?: Run[],
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (cachedRuns) queryClient.setQueryData(["thread", "thread-1"], cachedRuns);
  const rendered = renderHook(
    () => {
      const stream = useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
        onFinish,
      });
      const usage = useThreadTokenUsage("thread-1", stream.tokenUsageRun);
      return { ...stream, usage };
    },
    { wrapper: createWrapper(queryClient) },
  );
  return { queryClient, ...rendered };
}

beforeEach(() => {
  rs.useFakeTimers({
    toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval"],
  });
  window.sessionStorage.clear();
  clientMockState.listRuns.mockReset();
  clientMockState.listRuns.mockResolvedValue([ACTIVE_RUN]);
  clientMockState.joinStream.mockReset();
  clientMockState.cancel.mockClear();
  clientMockState.getHistory.mockReset();
  clientMockState.getHistory.mockResolvedValue([]);
  toastMockState.error.mockReset();
  rs.stubGlobal(
    "fetch",
    rs.fn(
      async () =>
        new Response(
          JSON.stringify({ data: [], has_more: false, next_before_seq: null }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
    ),
  );
  rs.spyOn(console, "error").mockImplementation(() => undefined);
});

afterEach(() => {
  rs.useRealTimers();
  rs.unstubAllGlobals();
  rs.restoreAllMocks();
});

test("allows an equal fresh list to identify a different active run after reconnect ends", async () => {
  window.sessionStorage.setItem("lg:stream:thread-1", "ended");
  clientMockState.listRuns.mockImplementation(async () => [{ ...ACTIVE_RUN }]);
  let finish!: () => void;
  clientMockState.joinStream.mockImplementationOnce(async function* () {
    await new Promise<void>((resolve) => {
      finish = resolve;
    });
    yield { event: "custom", data: new RunStreamEnded("thread-1", "ended") };
  });
  clientMockState.joinStream.mockImplementation(async function* () {
    yield { event: "values", data: { messages: [] } };
  });
  const { result, unmount } = renderThread();
  try {
    await flushFrames();
    expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
    act(() => finish());
    await flushFrames();
    await act(async () => {
      await rs.advanceTimersByTimeAsync(100);
    });
    expect(clientMockState.listRuns.mock.calls.length).toBeGreaterThan(1);
    expect(result.current.activeRunId).toBe("run-active");
    expect(clientMockState.joinStream).toHaveBeenCalledTimes(2);
    expect(clientMockState.joinStream.mock.calls[1]?.[1]).toBe("run-active");
  } finally {
    unmount();
  }
});

test.each(["unavailable", "queued after EOF", "queued after end"])(
  "polls and stops %s while SDK history is pending",
  async (mode) => {
    const successor = { ...ACTIVE_RUN, run_id: "run-next" };
    const target = mode === "unavailable" ? ACTIVE_RUN : successor;
    const handoff: Run[] = [successor, { ...ACTIVE_RUN, status: "success" }];
    const original = fetch;
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const path =
          typeof input === "string"
            ? input
            : input instanceof URL
              ? input.href
              : input.url;
        if (path.endsWith("/runs/run-active")) return Response.json(ACTIVE_RUN);
        if (path.includes("/runs/run-active/stream"))
          return new Response(
            mode === "queued after end"
              ? "event: end\ndata: null\n\n"
              : 'event: values\ndata: {"messages":[]}\n\n',
            {
              headers: { "Content-Type": "text/event-stream" },
            },
          );
        return original(input, init);
      },
    );
    const runs = getAPIClient(true).runs;
    clientMockState.joinStream.mockImplementation(runs.joinStream.bind(runs));
    let release!: () => void;
    const history = new Promise<unknown[]>((resolve) => {
      release = () => resolve([]);
    });
    clientMockState.getHistory.mockImplementation(() => history);
    window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    const { result, unmount, queryClient } = renderThread();
    try {
      await flushFrames();
      expect(clientMockState.getHistory).toHaveBeenCalled();
      expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBeNull();
      if (target === successor) {
        clientMockState.listRuns.mockResolvedValue(handoff);
        await act(async () => {
          await queryClient.invalidateQueries({
            queryKey: ["thread", "thread-1"],
            exact: true,
          });
        });
        await flushFrames();
        expect(result.current.activeRunId).toBe("run-next");
        expect(result.current.tokenUsageRun.active).toBe(true);
      }
      const reads = clientMockState.listRuns.mock.calls.length;
      await act(async () => {
        await rs.advanceTimersByTimeAsync(2001);
      });
      await act(async () => {
        await result.current.thread.stop();
      });
      expect(clientMockState.cancel).toHaveBeenCalledTimes(1);
      expect(clientMockState.cancel).toHaveBeenCalledWith(
        "thread-1",
        target.run_id,
      );
      expect(clientMockState.listRuns.mock.calls.length).toBeGreaterThan(
        reads + 1,
      );
      clientMockState.listRuns.mockResolvedValue([
        { ...target, status: "interrupted" },
      ]);
      await act(async () => {
        await rs.advanceTimersByTimeAsync(2100);
      });
      await flushFrames();
      expect(result.current.tokenUsageRun).toEqual({
        active: false,
        settledRunId: target.run_id,
      });
      act(() => release());
      await flushFrames();
      expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
      expect(result.current.tokenUsageRun.settledRunId).toBe(target.run_id);
    } finally {
      release();
      unmount();
    }
  },
);

test.each(["empty", "failed", "pending"])(
  "keeps a native reconnect ahead of a cached older active run with %s reads",
  async (mode) => {
    window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    const previous = { ...ACTIVE_RUN, run_id: "previous" };
    if (mode === "failed")
      clientMockState.listRuns.mockRejectedValue(new Error("offline"));
    else if (mode === "pending")
      clientMockState.listRuns.mockImplementation(
        () => new Promise<Run[]>(() => undefined),
      );
    else clientMockState.listRuns.mockResolvedValue([]);
    const original = fetch;
    let total = 120;
    const reads: boolean[] = [];
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const path =
          typeof input === "string"
            ? input
            : input instanceof URL
              ? input.href
              : input.url;
        if (!path.includes("/token-usage")) return original(input, init);
        reads.push(path.includes("include_active=true"));
        return Response.json({ thread_id: "thread-1", total_tokens: total });
      },
    );
    let finish!: () => void;
    clientMockState.joinStream.mockImplementation(async function* () {
      yield { event: "values", data: { messages: [] } };
      await new Promise<void>((resolve) => {
        finish = resolve;
      });
      yield {
        event: "custom",
        data: new RunStreamEnded("thread-1", "run-active"),
      };
    });
    const { result, unmount } = renderThread(undefined, [previous]);
    try {
      await flushFrames();
      expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe(
        "run-active",
      );
      reads.length = 0;
      act(() => finish());
      await flushFrames();
      expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
      expect(result.current.tokenUsageRun.settledRunId).toBe("run-active");
      expect(reads).toEqual([false]);
      total = 160;
      await act(async () => {
        await rs.advanceTimersByTimeAsync(3001);
      });
      await flushFrames();
      expect(reads).toEqual([false, false]);
      expect(result.current.usage.data?.total_tokens).toBe(160);
      expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
    } finally {
      unmount();
    }
  },
);

test.each(["terminal preflight", "end frame", "error frame"])(
  "settles on %s even without a history head or runs list",
  async (reason) => {
    const original = fetch;
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const path =
          typeof input === "string"
            ? input
            : input instanceof URL
              ? input.href
              : input.url;
        if (path.endsWith("/runs/run-active"))
          return Response.json({
            ...ACTIVE_RUN,
            status: reason === "terminal preflight" ? "success" : "running",
          });
        if (path.includes("/runs/run-active/stream"))
          return new Response(
            (reason === "error frame"
              ? 'event: error\ndata: {"error":"RunError","message":"run failed"}\n\n'
              : "") + "event: end\ndata: null\n\n",
            {
              headers: { "Content-Type": "text/event-stream" },
            },
          );
        return original(input, init);
      },
    );
    const runs = getAPIClient(true).runs;
    clientMockState.joinStream.mockImplementation(runs.joinStream.bind(runs));
    clientMockState.listRuns.mockResolvedValue([]);
    window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    const { result, unmount } = renderThread();
    try {
      await flushFrames();
      await act(async () => {
        await rs.advanceTimersByTimeAsync(5000);
      });
      expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
      if (reason === "error frame")
        expect(toastMockState.error).toHaveBeenCalledTimes(1);
      expect(result.current.tokenUsageRun).toEqual({
        active: false,
        settledRunId: "run-active",
      });
    } finally {
      unmount();
    }
  },
);

test.each(["remote worker", "early EOF"])(
  "observes a running run after %s with existing history",
  async (reason) => {
    const original = fetch;
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const path =
          typeof input === "string"
            ? input
            : input instanceof URL
              ? input.href
              : input.url;
        if (path.endsWith("/runs/run-active")) return Response.json(ACTIVE_RUN);
        if (path.includes("/runs/run-active/stream")) {
          return reason === "remote worker"
            ? Response.json(
                {
                  detail:
                    "Run run-active is not active on this worker and cannot be streamed",
                },
                { status: 409 },
              )
            : new Response('event: values\ndata: {"messages":[]}\n\n', {
                headers: { "Content-Type": "text/event-stream" },
              });
        }
        return original(input, init);
      },
    );
    const runs = getAPIClient(true).runs;
    clientMockState.joinStream.mockImplementation(runs.joinStream.bind(runs));
    clientMockState.getHistory.mockResolvedValue([
      {
        values: { messages: [], title: "Earlier turn" },
        next: [],
        tasks: [],
        metadata: {},
        created_at: "2026-11-27T00:00:00Z",
        checkpoint: {
          thread_id: "thread-1",
          checkpoint_ns: "",
          checkpoint_id: "checkpoint-1",
        },
        parent_checkpoint: null,
      },
    ]);
    const onFinish = rs.fn();
    const { result, unmount } = renderThread(onFinish);
    try {
      await flushFrames();
      await act(async () => {
        await rs.advanceTimersByTimeAsync(6000);
      });
      expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
      expect(clientMockState.getHistory).toHaveBeenCalled();
      expect(onFinish).not.toHaveBeenCalled();
      expect(result.current.thread.isLoading).toBe(false);
      expect(result.current.tokenUsageRun).toEqual({
        active: true,
        settledRunId: undefined,
      });
      clientMockState.listRuns.mockResolvedValue([
        { ...ACTIVE_RUN, status: "success" },
      ]);
      await act(async () => {
        await rs.advanceTimersByTimeAsync(2001);
      });
      await flushFrames();
      expect(result.current.tokenUsageRun).toEqual({
        active: false,
        settledRunId: "run-active",
      });
      expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
    } finally {
      unmount();
    }
  },
);

test("rejoins when the SDK's reconnect fails before the runs read", async () => {
  let resolveRuns!: (runs: Run[]) => void;
  clientMockState.listRuns.mockImplementation(
    () =>
      new Promise<Run[]>((resolve) => {
        resolveRuns = resolve;
      }),
  );
  clientMockState.joinStream.mockImplementationOnce(async function* () {
    throw new Error("network down");
  });
  clientMockState.joinStream.mockImplementation(async function* () {
    yield { event: "values", data: { messages: [] } };
  });
  window.sessionStorage.setItem("lg:stream:thread-1", "run-active");

  const { unmount } = renderThread();
  await flushFrames();
  // The SDK made its single reconnect; it failed and nothing else joined.
  expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
  expect(clientMockState.joinStream.mock.calls[0]?.[1]).toBe("run-active");

  act(() => resolveRuns([ACTIVE_RUN]));
  await flushFrames();

  expect(clientMockState.joinStream).toHaveBeenCalledTimes(2);
  expect(clientMockState.joinStream.mock.calls[1]?.[1]).toBe("run-active");
  unmount();
});

test("rejoins when the SDK's reconnect drops after the runs read", async () => {
  let dropStream!: () => void;
  clientMockState.joinStream.mockImplementationOnce(async function* () {
    yield { event: "values", data: { messages: [] } };
    await new Promise<void>((resolve) => {
      dropStream = resolve;
    });
    throw new Error("connection reset");
  });
  clientMockState.joinStream.mockImplementation(async function* () {
    yield { event: "values", data: { messages: [] } };
  });
  window.sessionStorage.setItem("lg:stream:thread-1", "run-active");

  const { result, unmount } = renderThread();
  await flushFrames();
  expect(clientMockState.listRuns).toHaveBeenCalled();
  expect(result.current.thread.isLoading).toBe(true);
  expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);

  act(() => dropStream());
  await flushFrames();

  expect(clientMockState.joinStream).toHaveBeenCalledTimes(2);
  expect(clientMockState.joinStream.mock.calls[1]?.[1]).toBe("run-active");
  unmount();
});

// The chat page's listener shows a browser notification, and Chrome for
// Android throws from `new Notification()`. The SDK calls onFinish inside the
// stream's try, so an escaping throw would turn the finished run into a
// stream error and skip the hook's finish bookkeeping.
test("keeps a run finished when the page's onFinish listener throws", async () => {
  // The SDK calls onFinish only with the thread's head after the stream.
  clientMockState.getHistory.mockResolvedValue([
    {
      values: { messages: [], title: "Done" },
      next: [],
      tasks: [],
      metadata: {},
      created_at: "2026-11-27T00:00:00Z",
      checkpoint: {
        thread_id: "thread-1",
        checkpoint_ns: "",
        checkpoint_id: "checkpoint-1",
      },
      parent_checkpoint: null,
    },
  ]);
  clientMockState.joinStream.mockImplementation(async function* () {
    yield { event: "values", data: { messages: [] } };
  });
  window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
  const listenerError = new TypeError("Illegal constructor");
  const onFinish = rs.fn(() => {
    throw listenerError;
  });

  const { queryClient, result, unmount } = renderThread(onFinish);
  const invalidateQueries = rs.spyOn(queryClient, "invalidateQueries");
  await flushFrames();

  expect(onFinish).toHaveBeenCalledTimes(1);
  expect(result.current.thread.isLoading).toBe(false);
  expect(result.current.thread.error).toBeUndefined();
  expect(toastMockState.error).not.toHaveBeenCalled();
  // The finish bookkeeping after the listener still refreshes the thread list.
  expect(invalidateQueries).toHaveBeenCalledWith({
    queryKey: ["threads", "search"],
  });
  expect(console.error).toHaveBeenCalledWith(
    "Thread onFinish listener failed:",
    listenerError,
  );
  unmount();
});
