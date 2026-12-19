import type { Run } from "@langchain/langgraph-sdk";
import { afterEach, beforeEach, expect, rs, test } from "@rstest/core";
import {
  focusManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";

import { RunStreamUnavailable } from "@/core/api/api-client";
import { AuthQueryScopeContext } from "@/core/auth/query-scope";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { selectHeaderTokenUsage } from "@/core/messages/usage";
import { DEFAULT_LOCAL_SETTINGS } from "@/core/settings/local";
import { useThreadStream, useThreadTokenUsage } from "@/core/threads/hooks";

type StreamOptions = {
  onCustomEvent?: (event: unknown) => void;
  onCreated?: (meta: { thread_id: string; run_id: string }) => void;
  onError?: (
    error: unknown,
    run?: { thread_id: string; run_id: string },
  ) => void;
  onFinish?: (
    state: {
      values: { artifacts: never[]; messages: never[]; title: string };
    },
    run?: { thread_id: string; run_id: string },
  ) => void;
};

const apiMockState = rs.hoisted(() => ({
  getRun: rs.fn(
    async (
      _threadId: string,
      _runId: string,
      _options?: { signal?: AbortSignal },
    ): Promise<Run> => {
      throw new Error("unavailable");
    },
  ),
  listRuns: rs.fn(
    async (_threadId: string, _options?: { signal?: AbortSignal }) =>
      [] as Run[],
  ),
  // GET /api/threads/thread-1/inputs reports this as the active run.
  inputsActiveRunId: null as string | null,
}));

const streamMockState = rs.hoisted(() => ({
  isLoading: false,
  joinStream: rs.fn(async (_runId: string) => undefined),
  options: undefined as StreamOptions | undefined,
}));

rs.mock("@/core/api", () => ({
  getAPIClient: () => ({
    runs: { list: apiMockState.listRuns, get: apiMockState.getRun },
  }),
}));

rs.mock("@langchain/langgraph-sdk/react", () => ({
  useStream: (options: StreamOptions) => {
    streamMockState.options = options;
    return {
      isLoading: streamMockState.isLoading,
      joinStream: streamMockState.joinStream,
      messages: [],
      stop: async () => undefined,
      submit: async () => undefined,
      values: {
        artifacts: [],
        messages: [],
        title: "",
        todos: [],
      },
    };
  },
}));

const ACTIVE_RUN = {
  run_id: "run-active",
  status: "running",
} as Run;
const ACTIVE_RUN_META = {
  thread_id: "thread-1",
  run_id: "run-active",
};

function createWrapper(queryClient: QueryClient, account?: string) {
  return function ActiveRunRejoinTestWrapper({
    children,
  }: {
    children: ReactNode;
  }) {
    const content = createElement(
      I18nContext.Provider,
      {
        value: {
          locale: "en-US",
          setLocale: () => undefined,
          t: enUS,
        },
      },
      children,
    );
    return createElement(
      QueryClientProvider,
      { client: queryClient },
      account
        ? createElement(
            AuthQueryScopeContext.Provider,
            { value: account },
            content,
          )
        : content,
    );
  };
}

async function flushFrames() {
  for (let index = 0; index < 6; index += 1) {
    await act(async () => {
      await rs.advanceTimersByTimeAsync(0);
    });
  }
}

function renderThread(threadId = "thread-1", account?: string) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const rendered = renderHook(
    ({ activeThreadId }: { activeThreadId: string }) =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: activeThreadId,
      }),
    {
      initialProps: { activeThreadId: threadId },
      wrapper: createWrapper(queryClient, account),
    },
  );
  return { queryClient, ...rendered };
}

function requestURL(input: RequestInfo | URL) {
  const url =
    typeof input === "string"
      ? input
      : input instanceof URL
        ? input.href
        : input.url;
  return new URL(url, "http://localhost");
}

function failActiveRecoveredStream() {
  streamMockState.options?.onError?.(
    new Error("disconnected"),
    ACTIVE_RUN_META,
  );
}

beforeEach(() => {
  rs.useFakeTimers({
    toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval"],
  });
  window.sessionStorage.clear();
  apiMockState.listRuns.mockReset();
  apiMockState.getRun.mockReset();
  apiMockState.listRuns.mockResolvedValue([ACTIVE_RUN]);
  apiMockState.inputsActiveRunId = null;
  streamMockState.isLoading = false;
  streamMockState.joinStream.mockReset();
  streamMockState.joinStream.mockResolvedValue(undefined);
  streamMockState.options = undefined;
  rs.stubGlobal(
    "fetch",
    rs.fn(async (input: RequestInfo | URL) => {
      const path = requestURL(input).pathname;
      const body =
        path === "/api/features"
          ? { run_inputs: true }
          : path === "/api/threads/thread-1/inputs"
            ? { items: [], active_run_id: apiMockState.inputsActiveRunId }
            : { data: [], has_more: false, next_before_seq: null };
      return new Response(JSON.stringify(body), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
});

afterEach(() => {
  rs.useRealTimers();
  rs.unstubAllGlobals();
});

test("joins the newest active run when a reopened tab has no reconnect pointer", async () => {
  const { unmount } = renderThread();
  await flushFrames();

  expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);
  expect(streamMockState.joinStream).toHaveBeenCalledWith("run-active");
  expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe(
    "run-active",
  );

  unmount();
  expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBeNull();
});

test("leaves a matching reconnect pointer to the SDK without joining twice", async () => {
  window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
  const { unmount } = renderThread();
  await flushFrames();

  expect(streamMockState.joinStream).not.toHaveBeenCalled();
  expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe(
    "run-active",
  );

  unmount();
});

test("takes over a failed same-tab reconnect with bounded recovery", async () => {
  window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
  const { unmount } = renderThread();
  await flushFrames();
  expect(streamMockState.joinStream).not.toHaveBeenCalled();

  // The SDK keeps its pointer when its single reconnect fails.
  act(() => failActiveRecoveredStream());
  await flushFrames();
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);
  expect(streamMockState.joinStream).toHaveBeenCalledWith("run-active");
  expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe(
    "run-active",
  );

  act(() => failActiveRecoveredStream());
  await act(async () => {
    await rs.advanceTimersByTimeAsync(1_000);
  });
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(2);

  act(() => failActiveRecoveredStream());
  await act(async () => {
    await rs.advanceTimersByTimeAsync(2_000);
  });
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(3);

  act(() => failActiveRecoveredStream());
  await act(async () => {
    await rs.advanceTimersByTimeAsync(10_000);
  });
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(3);

  unmount();
});

test("recovers a same-tab reconnect that failed before the runs read", async () => {
  let resolveRuns!: (runs: Run[]) => void;
  apiMockState.listRuns.mockImplementation(
    () =>
      new Promise<Run[]>((resolve) => {
        resolveRuns = resolve;
      }),
  );
  window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
  const { unmount } = renderThread();
  await flushFrames();

  act(() => failActiveRecoveredStream());
  expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBeNull();
  expect(streamMockState.joinStream).not.toHaveBeenCalled();

  act(() => resolveRuns([ACTIVE_RUN]));
  await flushFrames();

  expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);
  expect(streamMockState.joinStream).toHaveBeenCalledWith("run-active");
  unmount();
});

test.each(["success", "error", "timeout", "interrupted"])(
  "does not rejoin a released same-tab reconnect whose run ended with %s",
  async (status) => {
    let resolveRuns!: (runs: Run[]) => void;
    apiMockState.listRuns.mockImplementation(
      () =>
        new Promise<Run[]>((resolve) => {
          resolveRuns = resolve;
        }),
    );
    window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    const { unmount } = renderThread();
    await flushFrames();

    // This hook never streamed the run, so completedRunIdsRef cannot guard
    // it; only the server-reported status keeps recovery from rejoining.
    act(() => failActiveRecoveredStream());
    act(() => resolveRuns([{ ...ACTIVE_RUN, status } as Run]));
    await flushFrames();
    await act(async () => {
      await rs.advanceTimersByTimeAsync(10_000);
    });

    expect(streamMockState.joinStream).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBeNull();
    unmount();
  },
);

test("leaves a failed submitted run to the submit flow", async () => {
  apiMockState.listRuns.mockResolvedValue([]);
  const { queryClient, unmount } = renderThread();
  await flushFrames();

  act(() => {
    window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    streamMockState.options?.onCreated?.(ACTIVE_RUN_META);
  });
  act(() => {
    queryClient.setQueryData(["thread", "thread-1"], [ACTIVE_RUN]);
  });
  await flushFrames();
  act(() => failActiveRecoveredStream());
  await act(async () => {
    await rs.advanceTimersByTimeAsync(10_000);
  });

  expect(streamMockState.joinStream).not.toHaveBeenCalled();
  expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe(
    "run-active",
  );
  unmount();
});

test.each([
  ["has no run metadata", undefined],
  [
    "belongs to another thread",
    { thread_id: "thread-2", run_id: "run-active" },
  ],
  ["belongs to another run", { thread_id: "thread-1", run_id: "run-other" }],
])(
  "keeps the recovered-run pointer when an error %s",
  async (_caseName, run) => {
    const { unmount } = renderThread();
    await flushFrames();
    expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);

    act(() =>
      streamMockState.options?.onError?.(new Error("history failed"), run),
    );
    expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe(
      "run-active",
    );

    await act(async () => {
      await rs.advanceTimersByTimeAsync(10_000);
    });
    expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);

    unmount();
  },
);

test("retries a failed recovered stream twice with bounded backoff", async () => {
  const { unmount } = renderThread();
  await flushFrames();
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);

  act(() => failActiveRecoveredStream());
  await act(async () => {
    await rs.advanceTimersByTimeAsync(999);
  });
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);
  await act(async () => {
    await rs.advanceTimersByTimeAsync(1);
  });
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(2);

  act(() => failActiveRecoveredStream());
  await act(async () => {
    await rs.advanceTimersByTimeAsync(1_999);
  });
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(2);
  await act(async () => {
    await rs.advanceTimersByTimeAsync(1);
  });
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(3);

  act(() => failActiveRecoveredStream());
  await act(async () => {
    await rs.advanceTimersByTimeAsync(10_000);
  });
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(3);

  unmount();
});

test("does not retry after the recovered run finishes", async () => {
  const { unmount } = renderThread();
  await flushFrames();
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);

  act(() =>
    streamMockState.options?.onFinish?.({
      values: { artifacts: [], messages: [], title: "Done" },
    }),
  );
  await act(async () => {
    await rs.advanceTimersByTimeAsync(10_000);
  });

  expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);
  unmount();
});

test("cancels a pending retry when the recovered stream unmounts", async () => {
  const { unmount } = renderThread();
  await flushFrames();
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);

  act(() => failActiveRecoveredStream());
  unmount();
  await act(async () => {
    await rs.advanceTimersByTimeAsync(10_000);
  });

  expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);
  expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBeNull();
});

test("clears the old retry when the active run changes", async () => {
  const { queryClient, unmount } = renderThread();
  await flushFrames();
  expect(streamMockState.joinStream).toHaveBeenCalledWith("run-active");

  act(() => failActiveRecoveredStream());
  const nextRuns = [{ ...ACTIVE_RUN, run_id: "run-next", status: "pending" }];
  apiMockState.listRuns.mockResolvedValue(nextRuns as Run[]);
  act(() => {
    queryClient.setQueryData(["thread", "thread-1"], nextRuns);
  });
  await flushFrames();
  await act(async () => {
    await rs.advanceTimersByTimeAsync(10_000);
  });

  expect(streamMockState.joinStream).toHaveBeenCalledTimes(2);
  expect(streamMockState.joinStream).toHaveBeenLastCalledWith("run-next");
  expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe("run-next");
  unmount();
});

test.each(["submitted", "same-tab reconnect"])(
  "does not rejoin a finished %s run while the runs cache is stale",
  async (kind) => {
    if (kind === "same-tab reconnect") {
      window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    }
    streamMockState.isLoading = true;
    const { rerender, unmount } = renderThread();
    await flushFrames();
    expect(streamMockState.joinStream).not.toHaveBeenCalled();

    // The SDK removes its pointer before onFinish. Keep the runs refetch
    // pending so the effect still sees the previous "running" snapshot.
    apiMockState.listRuns.mockImplementation(
      () =>
        new Promise(() => {
          // Keep the cached running snapshot until the hook unmounts.
        }),
    );
    act(() => {
      window.sessionStorage.removeItem("lg:stream:thread-1");
      streamMockState.options?.onFinish?.(
        { values: { artifacts: [], messages: [], title: "Done" } },
        { thread_id: "thread-1", run_id: "run-active" },
      );
      streamMockState.isLoading = false;
    });
    rerender({ activeThreadId: "thread-1" });
    await flushFrames();

    expect(streamMockState.joinStream).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBeNull();
    unmount();
  },
);

test("does not rejoin a finished run discovered by a delayed initial runs read", async () => {
  let resolveRuns!: (runs: Run[]) => void;
  apiMockState.listRuns.mockImplementation(
    () =>
      new Promise<Run[]>((resolve) => {
        resolveRuns = resolve;
      }),
  );
  streamMockState.isLoading = true;
  const { rerender, unmount } = renderThread();
  await flushFrames();

  act(() => {
    streamMockState.options?.onFinish?.(
      { values: { artifacts: [], messages: [], title: "Done" } },
      { thread_id: "thread-1", run_id: "run-active" },
    );
    streamMockState.isLoading = false;
    resolveRuns([ACTIVE_RUN]);
  });
  rerender({ activeThreadId: "thread-1" });
  await flushFrames();

  expect(streamMockState.joinStream).not.toHaveBeenCalled();
  unmount();
});

test("still recovers a different active run after an earlier run finishes", async () => {
  streamMockState.isLoading = true;
  const { queryClient, rerender, unmount } = renderThread();
  await flushFrames();

  apiMockState.listRuns.mockImplementation(
    () =>
      new Promise(() => {
        // Keep the cached running snapshot until the hook unmounts.
      }),
  );
  act(() => {
    streamMockState.options?.onFinish?.(
      { values: { artifacts: [], messages: [], title: "Done" } },
      { thread_id: "thread-1", run_id: "run-active" },
    );
    streamMockState.isLoading = false;
  });
  rerender({ activeThreadId: "thread-1" });
  await flushFrames();
  expect(streamMockState.joinStream).not.toHaveBeenCalled();

  act(() => {
    queryClient.setQueryData(
      ["thread", "thread-1"],
      [{ ...ACTIVE_RUN, run_id: "run-next", status: "pending" }],
    );
  });
  await flushFrames();

  expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);
  expect(streamMockState.joinStream).toHaveBeenCalledWith("run-next");
  unmount();
});

test("exposes the active run's server start until that run finishes", async () => {
  apiMockState.listRuns.mockResolvedValue([
    { ...ACTIVE_RUN, created_at: "2026-11-04T08:00:00.250000+00:00" },
  ]);
  const { result, rerender, unmount } = renderThread();
  await flushFrames();

  expect(result.current.activeRunStartedAt).toBe(
    Date.UTC(2026, 10, 4, 8, 0, 0, 250),
  );

  // The cached runs list can still say "running" after the stream finishes.
  apiMockState.listRuns.mockImplementation(() => new Promise(() => undefined));
  act(() => {
    streamMockState.options?.onFinish?.(
      { values: { artifacts: [], messages: [], title: "Done" } },
      ACTIVE_RUN_META,
    );
  });
  rerender({ activeThreadId: "thread-1" });

  expect(result.current.activeRunStartedAt).toBeNull();
  unmount();
});

function historyReads() {
  return rs
    .mocked(fetch)
    .mock.calls.filter(([input]) =>
      requestURL(input).pathname.startsWith("/api/threads/thread-1/messages"),
    ).length;
}

async function exhaustActiveRunRecovery() {
  await flushFrames();
  act(() => failActiveRecoveredStream());
  await act(async () => {
    await rs.advanceTimersByTimeAsync(1_000);
  });
  act(() => failActiveRecoveredStream());
  await act(async () => {
    await rs.advanceTimersByTimeAsync(2_000);
  });
  act(() => failActiveRecoveredStream());
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(3);
}

test("settles a run that finishes after recovery gives up", async () => {
  apiMockState.inputsActiveRunId = "run-active";
  const { result, unmount } = renderThread("thread-1", "account-1");
  await exhaustActiveRunRecovery();
  await flushFrames();
  expect(result.current.thread.isLoading).toBe(true);

  // The run keeps going on the server: keep watching it, without a 4th join.
  const runsReads = apiMockState.listRuns.mock.calls.length;
  await act(async () => {
    await rs.advanceTimersByTimeAsync(4_000);
  });
  expect(apiMockState.listRuns.mock.calls.length).toBe(runsReads + 2);
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(3);
  expect(result.current.thread.isLoading).toBe(true);

  apiMockState.listRuns.mockResolvedValue([
    { ...ACTIVE_RUN, status: "success" },
  ]);
  apiMockState.inputsActiveRunId = null;
  const historyBefore = historyReads();
  await act(async () => {
    await rs.advanceTimersByTimeAsync(2_000);
  });
  await flushFrames();

  expect(result.current.activeRunId).toBeUndefined();
  expect(result.current.thread.isLoading).toBe(false);
  // No onFinish arrives for this run, so the end refreshes the thread instead.
  expect(historyReads()).toBeGreaterThan(historyBefore);

  const settledReads = apiMockState.listRuns.mock.calls.length;
  await act(async () => {
    await rs.advanceTimersByTimeAsync(10_000);
  });
  expect(apiMockState.listRuns.mock.calls.length).toBe(settledReads);
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(3);
  unmount();
});

test.each([
  { inputsAfterEnd: null, case: "drops it" },
  // A lagging or failed inputs refetch: the runs read alone must end the run.
  { inputsAfterEnd: "run-active", case: "still reports it" },
])(
  "settles a run known only from the inputs read when that read $case",
  async ({ inputsAfterEnd }) => {
    // The first runs read fails, so only the inputs read knows the run.
    apiMockState.listRuns.mockRejectedValue(new Error("offline"));
    apiMockState.inputsActiveRunId = "run-active";
    const { result, unmount } = renderThread("thread-1", "account-1");
    // Recovery joins once the features and inputs reads resolve.
    await act(async () => {
      await rs.advanceTimersByTimeAsync(100);
    });
    expect(streamMockState.joinStream).toHaveBeenCalledWith("run-active");
    await exhaustActiveRunRecovery();
    await flushFrames();
    expect(result.current.thread.isLoading).toBe(true);

    // Still offline: keep watching the run, without a 4th join.
    const runsReads = apiMockState.listRuns.mock.calls.length;
    await act(async () => {
      await rs.advanceTimersByTimeAsync(4_000);
    });
    expect(apiMockState.listRuns.mock.calls.length).toBe(runsReads + 2);
    expect(result.current.thread.isLoading).toBe(true);

    // The connection recovers after the run ended. The cached inputs read still
    // reports the run, so the runs read must end it.
    apiMockState.listRuns.mockResolvedValue([
      { ...ACTIVE_RUN, status: "success" },
    ]);
    apiMockState.inputsActiveRunId = inputsAfterEnd;
    const historyBefore = historyReads();
    await act(async () => {
      await rs.advanceTimersByTimeAsync(2_000);
    });
    await flushFrames();

    expect(result.current.activeRunId).toBeUndefined();
    expect(result.current.thread.isLoading).toBe(false);
    expect(historyReads()).toBeGreaterThan(historyBefore);

    const settledReads = apiMockState.listRuns.mock.calls.length;
    await act(async () => {
      await rs.advanceTimersByTimeAsync(10_000);
    });
    expect(apiMockState.listRuns.mock.calls.length).toBe(settledReads);
    expect(streamMockState.joinStream).toHaveBeenCalledTimes(3);
    unmount();
  },
);

test("keeps a watched run ended when a later runs read lags behind", async () => {
  const { result, unmount } = renderThread("thread-1", "account-1");
  await exhaustActiveRunRecovery();
  await flushFrames();
  expect(result.current.thread.isLoading).toBe(true);

  // The poll sees the end. The refetch that the end triggers comes from a
  // read that still says "running".
  apiMockState.listRuns
    .mockResolvedValueOnce([{ ...ACTIVE_RUN, status: "success" }])
    .mockResolvedValue([ACTIVE_RUN]);
  const runsReads = apiMockState.listRuns.mock.calls.length;
  await act(async () => {
    await rs.advanceTimersByTimeAsync(2_000);
  });
  await flushFrames();
  expect(apiMockState.listRuns.mock.calls.length).toBeGreaterThan(
    runsReads + 1,
  );

  await act(async () => {
    await rs.advanceTimersByTimeAsync(10_000);
  });
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(3);
  expect(result.current.thread.isLoading).toBe(false);
  unmount();
});

test("polls runs only while no stream follows the active run", async () => {
  // The SDK's own reconnect is streaming the run.
  streamMockState.isLoading = true;
  const { rerender, unmount } = renderThread();
  await flushFrames();
  const runsReads = apiMockState.listRuns.mock.calls.length;
  await act(async () => {
    await rs.advanceTimersByTimeAsync(10_000);
  });
  expect(apiMockState.listRuns.mock.calls.length).toBe(runsReads);

  streamMockState.isLoading = false;
  rerender({ activeThreadId: "thread-1" });
  await flushFrames();
  await act(async () => {
    await rs.advanceTimersByTimeAsync(2_000);
  });
  expect(apiMockState.listRuns.mock.calls.length).toBe(runsReads + 1);

  // A stream follows the run again: stop polling, and do not treat it as an end.
  const historyBefore = historyReads();
  streamMockState.isLoading = true;
  rerender({ activeThreadId: "thread-1" });
  await act(async () => {
    await rs.advanceTimersByTimeAsync(10_000);
  });
  expect(apiMockState.listRuns.mock.calls.length).toBe(runsReads + 1);
  expect(historyReads()).toBe(historyBefore);
  unmount();
});

async function advance(ms: number) {
  await act(async () => {
    await rs.advanceTimersByTimeAsync(ms);
  });
  await flushFrames();
}

test.each(["success", "interrupted", "error"] as const)(
  "recovers after repeated status failures and empty lists until %s without Run Inputs",
  async (status) => {
    streamMockState.isLoading = true;
    apiMockState.listRuns.mockResolvedValue([]);
    const client = new QueryClient();
    const original = fetch;
    const reads: boolean[] = [];
    let total = 120;
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = requestURL(input);
        if (!url.pathname.endsWith("/token-usage"))
          return original(input, init);
        reads.push(url.searchParams.has("include_active"));
        return Response.json({ thread_id: "thread-1", total_tokens: total });
      },
    );
    const { result, unmount } = renderHook(
      () => {
        const stream = useThreadStream({
          context: DEFAULT_LOCAL_SETTINGS.context,
          threadId: "thread-1",
        });
        const usage = useThreadTokenUsage("thread-1", stream.tokenUsageRun);
        return { stream, usage };
      },
      { wrapper: createWrapper(client) },
    );
    try {
      await flushFrames();
      expect(apiMockState.listRuns).toHaveBeenCalledTimes(1);
      apiMockState.listRuns
        .mockRejectedValueOnce(new Error("offline"))
        .mockRejectedValueOnce(new Error("still offline"));
      streamMockState.isLoading = false;
      act(failActiveRecoveredStream);
      await flushFrames();
      expect(apiMockState.listRuns).toHaveBeenCalledTimes(2);
      await advance(2001);
      expect(apiMockState.listRuns).toHaveBeenCalledTimes(3);
      await advance(4001);
      expect(apiMockState.listRuns.mock.calls.length).toBeGreaterThanOrEqual(4);
      expect(result.current.stream.tokenUsageRun.settledRunId).toBeUndefined();
      expect(reads).toEqual([true]);

      apiMockState.listRuns.mockResolvedValue([ACTIVE_RUN]);
      await advance(8001);
      expect(result.current.stream.activeRunId).toBe("run-active");
      expect(result.current.stream.tokenUsageRun.active).toBe(true);
      expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);
      expect(reads).toEqual([true, true]);
      reads.length = 0;
      apiMockState.listRuns.mockResolvedValue([{ ...ACTIVE_RUN, status }]);
      await advance(2001);
      expect(result.current.stream.tokenUsageRun.settledRunId).toBe(
        "run-active",
      );
      expect(reads).toEqual([false]);
      const stopped = apiMockState.listRuns.mock.calls.length;
      total = 160;
      await advance(20000);
      expect(reads).toEqual([false, false]);
      expect(result.current.usage.data?.total_tokens).toBe(160);
      expect(apiMockState.listRuns).toHaveBeenCalledTimes(stopped);
      expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);
    } finally {
      unmount();
      client.clear();
    }
  },
);

test.each(["missing", "active", "detail"])(
  "recovers after a hung %s status request without overlapping it",
  async (mode) => {
    apiMockState.listRuns.mockResolvedValue([]);
    const { result, unmount } = renderThread();
    try {
      await flushFrames();
      if (mode === "active")
        apiMockState.listRuns.mockResolvedValue([ACTIVE_RUN]);
      act(failActiveRecoveredStream);
      await advance(100);
      let pending!: AbortSignal;
      function stall<T>(signal: AbortSignal) {
        pending = signal;
        return new Promise<T>((_, reject) =>
          pending.addEventListener("abort", () =>
            reject(new DOMException("aborted", "AbortError")),
          ),
        );
      }
      if (mode === "detail")
        apiMockState.getRun.mockImplementationOnce((_, __, options) =>
          stall<Run>(options!.signal!),
        );
      else
        apiMockState.listRuns.mockImplementationOnce((_, options) =>
          stall<Run[]>(options!.signal!),
        );
      await advance(2100);
      const stalled =
        mode === "detail" ? apiMockState.getRun : apiMockState.listRuns;
      const reads = stalled.mock.calls.length;
      if (mode === "detail") {
        apiMockState.getRun.mockResolvedValue({
          ...ACTIVE_RUN,
          ...ACTIVE_RUN_META,
          status: "success",
        });
      } else {
        apiMockState.listRuns.mockResolvedValue([
          { ...ACTIVE_RUN, status: "success" },
        ]);
      }
      await advance(30000);
      expect(stalled).toHaveBeenCalledTimes(reads);
      expect(pending.aborted).toBe(false);
      await advance(31000);
      expect(pending.aborted).toBe(true);
      await advance(17000);
      expect(result.current.tokenUsageRun.settledRunId).toBe("run-active");
    } finally {
      unmount();
    }
  },
);

test.each(["same run", "new POST", "manual refresh", "stalled refresh"])(
  "retires a stalled live total during %s",
  async (mode) => {
    const client = new QueryClient();
    let slowSignal: AbortSignal | null | undefined;
    let refreshSignal: AbortSignal | null | undefined;
    let refresh!: (response: Response) => void;
    let release!: (response: Response) => void;
    let count = 0;
    rs.stubGlobal(
      "fetch",
      async (_input: RequestInfo | URL, init?: RequestInit) => {
        count++;
        if (count === 2) {
          slowSignal = init?.signal;
          return new Promise<Response>((resolve) => {
            release = resolve;
          });
        }
        if (count === 3 && mode !== "same run") {
          refreshSignal = init?.signal;
          return new Promise<Response>((resolve) => {
            refresh = resolve;
          });
        }
        return Response.json({
          thread_id: "thread-1",
          total_tokens: count === 1 ? 110 : 180,
        });
      },
    );
    const { result, rerender, unmount } = renderHook(
      (id: string | undefined) =>
        useThreadTokenUsage("thread-1", { active: true, activeRunId: id }),
      {
        initialProps: "a" as string | undefined,
        wrapper: createWrapper(client),
      },
    );
    try {
      await advance(5100);
      expect(slowSignal?.aborted).toBe(false);
      if (mode === "new POST") {
        rerender(undefined);
        await advance(100);
        rerender("b");
        await advance(100);
        expect(refreshSignal?.aborted).toBe(false);
        expect(result.current.headerUsage?.totalTokens).toBe(110);
        refresh(Response.json({ thread_id: "thread-1", total_tokens: 180 }));
        await advance(100);
      } else if (mode.endsWith("refresh")) {
        await advance(40000);
        // Opening context replaces the request without an idle render.
        void result.current.refetch();
        await advance(10000);
        expect(slowSignal?.aborted).toBe(true);
        expect(refreshSignal?.aborted).toBe(false);
        expect(result.current.headerUsage?.totalTokens).toBe(110);
        if (mode === "stalled refresh") {
          await advance(35100);
          expect(refreshSignal?.aborted).toBe(true);
          expect(result.current.headerUsage).toBeNull();
          await advance(5100);
        }
        refresh(
          Response.json({
            thread_id: "thread-1",
            total_tokens: mode === "manual refresh" ? 180 : 999,
          }),
        );
        await advance(100);
      } else {
        await advance(30000);
        expect(count).toBe(2);
        await advance(22000);
        await advance(5100);
      }
      expect(slowSignal?.aborted).toBe(true);
      release(Response.json({ thread_id: "thread-1", total_tokens: 999 }));
      await advance(100);
      expect(result.current.data?.total_tokens).toBe(180);
    } finally {
      unmount();
      client.clear();
    }
  },
);

test.each(["empty", "cached"])(
  "an applied queue receipt supersedes an unavailable stream with %s runs",
  async (mode) => {
    if (mode === "empty") apiMockState.listRuns.mockResolvedValue([]);
    window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    streamMockState.isLoading = true;
    const original = fetch;
    let applied = false;
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        if (requestURL(input).pathname.endsWith("/inputs"))
          return Response.json({
            active_run_id: applied ? "next" : "run-active",
            items: [
              {
                id: "queued",
                target_run_id: "run-active",
                run_id: applied ? "next" : undefined,
                mode: "queue",
                status: applied ? "applied" : "pending",
                text: "next",
                message_id: "queued",
                created_at: "2026-12-14T00:00:00Z",
              },
            ],
          });
        return original(input, init);
      },
    );
    const { result, rerender, unmount } = renderThread("thread-1", "account");
    try {
      await advance(100);
      expect(result.current.activeRunId).toBe("run-active");
      act(() => {
        window.sessionStorage.removeItem("lg:stream:thread-1");
        streamMockState.options?.onCustomEvent?.(
          new RunStreamUnavailable("thread-1", "run-active"),
        );
        streamMockState.isLoading = false;
      });
      rerender({ activeThreadId: "thread-1" });
      await advance(100);
      if (mode === "cached")
        apiMockState.listRuns.mockRejectedValue(new Error("offline"));
      applied = true;
      await advance(5200);
      expect(result.current.activeRunId).toBe("next");
      expect(result.current.canSendInput).toBe(true);
      expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);
      expect(streamMockState.joinStream).toHaveBeenCalledWith("next");
      act(failActiveRecoveredStream);
      await advance(100);
      expect(result.current.activeRunId).toBe("next");
    } finally {
      unmount();
    }
  },
);

test("empty status reads never replenish exhausted SSE retries", async () => {
  const { result, unmount } = renderThread();
  await exhaustActiveRunRecovery();
  apiMockState.listRuns.mockResolvedValue([]);
  await advance(2001);
  expect(result.current.tokenUsageRun.settledRunId).toBeUndefined();
  apiMockState.listRuns.mockResolvedValue([ACTIVE_RUN]);
  await advance(2001);
  expect(result.current.tokenUsageRun.active).toBe(true);
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(3);
  unmount();
});

test("remembers a direct terminal observation despite a stale running response", async () => {
  apiMockState.listRuns.mockResolvedValue([]);
  const { result, unmount } = renderThread();
  await flushFrames();
  apiMockState.listRuns
    .mockResolvedValueOnce([{ ...ACTIVE_RUN, status: "success" }])
    .mockResolvedValue([ACTIVE_RUN]);
  act(failActiveRecoveredStream);
  await advance(1);
  await advance(10000);
  expect(result.current.tokenUsageRun).toEqual({
    active: false,
    settledRunId: "run-active",
  });
  expect(streamMockState.joinStream).not.toHaveBeenCalled();
  unmount();
});

test.each(["navigate", "unmount"])(
  "pauses hidden probes, shares slow reads and cancels on %s",
  async (exit) => {
    apiMockState.listRuns.mockResolvedValue([]);
    const { result, rerender, unmount } = renderThread();
    try {
      await flushFrames();
      act(failActiveRecoveredStream);
      await flushFrames();
      focusManager.setFocused(false);
      await advance(8000);
      expect(apiMockState.listRuns).toHaveBeenCalledTimes(2);
      let release!: (runs: Run[]) => void;
      apiMockState.listRuns.mockReturnValueOnce(
        new Promise<Run[]>((resolve) => {
          release = resolve;
        }),
      );
      focusManager.setFocused(true);
      await advance(30000);
      expect(apiMockState.listRuns).toHaveBeenCalledTimes(3);
      const signal = apiMockState.listRuns.mock.calls[2]?.[1]?.signal;
      expect(signal?.aborted).toBe(false);
      if (exit === "navigate") rerender({ activeThreadId: "thread-2" });
      else unmount();
      await flushFrames();
      expect(signal?.aborted).toBe(true);
      release([ACTIVE_RUN]);
      const reads = apiMockState.listRuns.mock.calls.length;
      await advance(60000);
      expect(apiMockState.listRuns).toHaveBeenCalledTimes(reads);
      expect(streamMockState.joinStream).not.toHaveBeenCalled();
      expect(result.current.tokenUsageRun.settledRunId).toBeUndefined();
    } finally {
      focusManager.setFocused(undefined);
      if (exit === "navigate") unmount();
    }
  },
);

test("follows the next active run when the disconnected run falls outside the newest page", async () => {
  streamMockState.isLoading = true;
  apiMockState.listRuns.mockResolvedValue([]);
  const { result, unmount } = renderThread();
  try {
    await flushFrames();
    apiMockState.listRuns.mockResolvedValue([
      { ...ACTIVE_RUN, run_id: "next" },
      ...Array.from({ length: 99 }, (_, i) => ({
        ...ACTIVE_RUN,
        run_id: String(i),
        status: "success" as const,
      })),
    ]);
    const ended = {
      ...ACTIVE_RUN,
      ...ACTIVE_RUN_META,
      status: "success" as const,
    };
    apiMockState.getRun
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce({ ...ended, thread_id: "other" })
      .mockResolvedValueOnce({ ...ended, run_id: "other" })
      .mockResolvedValue(ended);
    act(() => streamMockState.options?.onCreated?.(ACTIVE_RUN_META));
    streamMockState.isLoading = false;
    act(failActiveRecoveredStream);
    await flushFrames();
    await advance(2001);
    await advance(4001);
    expect(result.current.tokenUsageRun.awaitingStatus).toBe(true);
    expect(streamMockState.joinStream).not.toHaveBeenCalled();
    await advance(8001);
    expect(result.current.activeRunId).toBe("next");
    expect(streamMockState.joinStream).toHaveBeenCalledWith("next");
    expect(apiMockState.getRun.mock.calls[0]?.slice(0, 2)).toEqual([
      "thread-1",
      "run-active",
    ]);
    expect(apiMockState.getRun).toHaveBeenCalledTimes(4);
  } finally {
    unmount();
  }
});

test.each(["failed", "stalled"])(
  "checks a cached active run by ID after a %s list",
  async (mode) => {
    const { result, unmount } = renderThread();
    try {
      await flushFrames();
      expect(apiMockState.getRun).not.toHaveBeenCalled();
      if (mode === "failed")
        apiMockState.listRuns.mockRejectedValue(new Error("offline"));
      else
        apiMockState.listRuns.mockImplementation(
          () => new Promise<Run[]>(() => undefined),
        );
      apiMockState.getRun.mockResolvedValue({
        ...ACTIVE_RUN,
        ...ACTIVE_RUN_META,
        status: "success",
      });
      act(failActiveRecoveredStream);
      await advance(2100);
      if (mode === "stalled") await advance(46000);
      expect(result.current.tokenUsageRun.settledRunId).toBe("run-active");
    } finally {
      unmount();
    }
  },
);

test("a pending list cannot delay the next status check by ID", async () => {
  apiMockState.listRuns.mockResolvedValue([]);
  const { result, unmount } = renderThread();
  try {
    await flushFrames();
    apiMockState.listRuns.mockImplementation(
      () => new Promise<Run[]>(() => undefined),
    );
    act(failActiveRecoveredStream);
    await flushFrames();
    expect(result.current.tokenUsageRun.awaitingStatus).toBe(true);
    apiMockState.getRun.mockResolvedValue({
      ...ACTIVE_RUN,
      ...ACTIVE_RUN_META,
      status: "success",
    });
    await advance(2001);
    expect(result.current.tokenUsageRun.settledRunId).toBe("run-active");
    expect(streamMockState.joinStream).not.toHaveBeenCalled();
  } finally {
    unmount();
  }
});

test("a stale active list cannot displace a submitted run before its first status", async () => {
  streamMockState.isLoading = true;
  const { result, rerender, unmount } = renderThread();
  await flushFrames();
  const next = { ...ACTIVE_RUN_META, run_id: "next" };
  act(() => streamMockState.options?.onCreated?.(next));
  streamMockState.isLoading = false;
  act(() => streamMockState.options?.onError?.(new Error("disconnect"), next));
  rerender({ activeThreadId: "thread-1" });
  await advance(2001);
  expect(streamMockState.joinStream).not.toHaveBeenCalled();
  expect(result.current.tokenUsageRun.settledRunId).toBeUndefined();
  apiMockState.listRuns.mockResolvedValue([
    { ...ACTIVE_RUN, run_id: "next", status: "success" },
  ]);
  await advance(4001);
  expect(result.current.tokenUsageRun.settledRunId).toBe("next");
  unmount();
});

test("keeps a joined stream and its terminal status ahead of late inputs", async () => {
  apiMockState.inputsActiveRunId = "old";
  const { result, queryClient, rerender, unmount } = renderThread(
    "thread-1",
    "account",
  );
  await flushFrames();
  expect(streamMockState.joinStream).toHaveBeenCalledWith("run-active");
  streamMockState.isLoading = true;
  rerender({ activeThreadId: "thread-1" });
  await advance(100);
  expect(result.current.activeRunId).toBe("run-active");
  expect(result.current.canSendInput).toBe(false);
  const ended = [{ ...ACTIVE_RUN, status: "success" }] as Run[];
  apiMockState.listRuns.mockResolvedValue(ended);
  act(() => {
    queryClient.setQueryData(["thread", "thread-1"], ended);
  });
  await advance(50);
  expect(result.current.tokenUsageRun).toEqual({
    active: false,
    settledRunId: "run-active",
  });
  streamMockState.isLoading = false;
  rerender({ activeThreadId: "thread-1" });
  await advance(3001);
  expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);
  expect(result.current.tokenUsageRun.active).toBe(false);
  unmount();
});

test("lagging Run Inputs cannot replace the submitted run reported by the list", async () => {
  streamMockState.isLoading = true;
  apiMockState.inputsActiveRunId = "old";
  const { result, rerender, unmount } = renderThread("thread-1", "account");
  await advance(100);
  act(() => streamMockState.options?.onCreated?.(ACTIVE_RUN_META));
  streamMockState.isLoading = false;
  act(failActiveRecoveredStream);
  rerender({ activeThreadId: "thread-1" });
  await advance(100);
  expect(result.current.activeRunId).toBe("run-active");
  expect(streamMockState.joinStream).not.toHaveBeenCalledWith("old");
  expect(result.current.canSendInput).toBe(false);
  await expect(
    result.current.sendInput("do not steer old", "steer"),
  ).rejects.toThrow(enUS.inputBox.runInputUnavailable);
  unmount();
});

test("a new submission supersedes a missing run and ignores late callbacks", async () => {
  apiMockState.listRuns.mockResolvedValue([]);
  const { result, unmount } = renderThread();
  await flushFrames();
  act(failActiveRecoveredStream);
  await flushFrames();
  const next = { ...ACTIVE_RUN_META, run_id: "next" };
  act(() => streamMockState.options?.onCreated?.(next));
  act(() => {
    streamMockState.options?.onFinish?.(
      { values: { artifacts: [], messages: [], title: "Old" } },
      ACTIVE_RUN_META,
    );
    failActiveRecoveredStream();
  });
  expect(result.current.tokenUsageRun.settledRunId).toBeUndefined();
  apiMockState.listRuns.mockResolvedValue([
    { ...ACTIVE_RUN, run_id: "next", status: "interrupted" },
  ]);
  await advance(2001);
  expect(result.current.tokenUsageRun.settledRunId).toBe("next");
  unmount();
});

test("polls active usage and cancels a slow snapshot when the run settles", async () => {
  const client = new QueryClient();
  const snapshot = (total_tokens: number) =>
    Response.json({ thread_id: "thread-1", total_tokens });
  let resolveSlow!: (value: Response) => void;
  const slow = new Promise<Response>((resolve) => {
    resolveSlow = resolve;
  });
  const request = rs
    .fn()
    .mockResolvedValueOnce(snapshot(110))
    .mockResolvedValueOnce(snapshot(120))
    .mockResolvedValueOnce(snapshot(100))
    .mockReturnValueOnce(slow)
    .mockResolvedValueOnce(snapshot(100))
    .mockResolvedValueOnce(snapshot(140));
  rs.stubGlobal("fetch", request);
  const { result, rerender, unmount } = renderHook(
    (active) =>
      useThreadTokenUsage("thread-1", {
        active,
        settledRunId: active ? undefined : "run-active",
      }),
    { initialProps: true, wrapper: createWrapper(client) },
  );
  try {
    await flushFrames();
    expect(String(request.mock.calls[0]?.[0])).toContain(
      "token-usage?include_active=true",
    );
    expect(result.current.data?.total_tokens).toBe(110);
    focusManager.setFocused(false);
    await advance(10000);
    expect(request).toHaveBeenCalledTimes(1);
    focusManager.setFocused(true);
    await act(async () => {
      await rs.advanceTimersByTimeAsync(5001);
    });
    expect(result.current.data?.total_tokens).toBe(120);
    await act(async () => {
      await rs.advanceTimersByTimeAsync(5000);
    });
    expect(result.current.data?.total_tokens).toBe(120);
    await act(async () => {
      await rs.advanceTimersByTimeAsync(5000);
    });
    expect(request).toHaveBeenCalledTimes(4);
    rerender(false);
    await flushFrames();
    expect(request.mock.calls[3]?.[1].signal.aborted).toBe(true);
    expect(String(request.mock.calls[4]?.[0])).not.toContain("include_active");
    expect(result.current.data?.total_tokens).toBe(120);
    await act(async () => {
      await rs.advanceTimersByTimeAsync(2000);
    });
    expect(result.current.data?.total_tokens).toBe(120);
    await act(async () => {
      await rs.advanceTimersByTimeAsync(1001);
    });
    resolveSlow(snapshot(125));
    await flushFrames();
    expect(result.current.data?.total_tokens).toBe(140);
    await act(async () => {
      await rs.advanceTimersByTimeAsync(10000);
    });
    expect(request).toHaveBeenCalledTimes(6);
  } finally {
    focusManager.setFocused(undefined);
    unmount();
    client.clear();
  }
});

test.each([
  "finish",
  "finish without metadata",
  "failed status read",
  "stale initial runs",
  "stop and finish",
  "interrupt",
  "disconnect",
  "unfollowed",
])("rechecks a delayed usage commit once after %s", async (path) => {
  streamMockState.isLoading = path !== "unfollowed";
  const beforeSubmit =
    path === "failed status read" || path === "finish without metadata";
  if (beforeSubmit) apiMockState.listRuns.mockResolvedValue([]);
  let releaseInitial!: (runs: Run[]) => void;
  if (path === "stale initial runs") {
    apiMockState.listRuns.mockReturnValueOnce(
      new Promise<Run[]>((resolve) => {
        releaseInitial = resolve;
      }),
    );
  }
  const client = new QueryClient();
  const original = fetch;
  let commit!: (value: number) => void;
  const persisted = new Promise<number>((resolve) => {
    commit = resolve;
  });
  let total = 120;
  void persisted.then((value) => {
    total = value;
  });
  const reads: boolean[] = [];
  rs.stubGlobal(
    "fetch",
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = requestURL(input);
      if (!url.pathname.endsWith("/token-usage")) return original(input, init);
      reads.push(url.searchParams.get("include_active") === "true");
      return Response.json({ thread_id: "thread-1", total_tokens: total });
    },
  );
  const { result, rerender, unmount } = renderHook(
    () => {
      const stream = useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
      });
      const usage = useThreadTokenUsage("thread-1", stream.tokenUsageRun);
      return { stream, usage };
    },
    { wrapper: createWrapper(client) },
  );
  try {
    await flushFrames();
    expect(result.current.usage.data?.total_tokens).toBe(120);
    expect(reads.at(-1)).toBe(true);
    reads.length = 0;
    apiMockState.listRuns.mockResolvedValue([
      {
        ...ACTIVE_RUN,
        status: path === "interrupt" ? "interrupted" : "success",
      },
    ]);
    if (path === "failed status read") {
      apiMockState.listRuns.mockRejectedValueOnce(new Error("offline"));
    }
    const disconnected = [
      "stale initial runs",
      "failed status read",
      "disconnect",
    ].includes(path);
    if (disconnected) {
      streamMockState.isLoading = false;
      act(() => failActiveRecoveredStream());
      rerender();
      await flushFrames();
    }
    if (path === "stale initial runs") {
      expect(result.current.stream.tokenUsageRun.settledRunId).toBe(
        "run-active",
      );
      releaseInitial([]);
    } else if (disconnected || path === "unfollowed") {
      if (path === "disconnect")
        expect(result.current.stream.tokenUsageRun.active).toBe(true);
      expect(result.current.stream.tokenUsageRun.settledRunId).toBeUndefined();
      expect(reads).toEqual([]);
      await act(async () => {
        // Include React Query's notification tick after the two-second poll.
        await rs.advanceTimersByTimeAsync(2001);
      });
    } else {
      await act(async () => {
        if (path === "stop and finish" || path === "interrupt") {
          await result.current.stream.thread.stop();
        }
        streamMockState.isLoading = false;
        if (path === "interrupt") return;
        for (let i = 0; i < 2; i++) {
          streamMockState.options?.onFinish?.(
            { values: { artifacts: [], messages: [], title: "Done" } },
            path === "finish without metadata" ? undefined : ACTIVE_RUN_META,
          );
        }
      });
      rerender();
    }
    await flushFrames();
    expect(result.current.usage.data?.total_tokens).toBe(120);
    expect(reads).toEqual([false]);
    await act(async () => {
      await rs.advanceTimersByTimeAsync(1600);
    });
    commit(160);
    await act(async () => {
      await rs.advanceTimersByTimeAsync(10000);
    });
    expect(result.current.usage.data?.total_tokens).toBe(160);
    expect(reads).toEqual([false, false]);
  } finally {
    unmount();
    client.clear();
  }
});

test.each([503, 404, 200, "timeout"] as const)(
  "selects the header independently of cached context across %s and disconnect",
  async (status) => {
    const client = new QueryClient();
    const snapshot = (total_tokens: number) =>
      Response.json({
        thread_id: "thread-1",
        total_tokens,
        context_usage: {
          token_count: total_tokens,
          max_context_tokens: 500,
          percentage: total_tokens / 5,
        },
      });
    let settle!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      settle = resolve;
    });
    const request = rs
      .fn()
      .mockResolvedValueOnce(snapshot(100))
      .mockResolvedValueOnce(
        status === "timeout"
          ? new Promise<Response>(() => undefined)
          : status === 200
            ? snapshot(175)
            : new Response(null, { status }),
      )
      .mockReturnValueOnce(pending)
      .mockResolvedValueOnce(new Response(null, { status: 503 }))
      .mockResolvedValueOnce(snapshot(190))
      .mockResolvedValueOnce(new Response(null, { status: 503 }));
    rs.stubGlobal("fetch", request);
    const { result, rerender, unmount } = renderHook(
      (phase: string) => {
        const usage = useThreadTokenUsage("thread-1", {
          active: phase === "live",
          awaitingStatus: phase === "disconnected",
          settledRunId: phase === "settled" ? "run-1" : undefined,
        });
        return {
          refetch: usage.refetch,
          percentage: usage.data?.context_usage?.percentage,
          total: selectHeaderTokenUsage({
            backendUsage: usage.headerUsage,
            messages: [100, 40].map((total_tokens, index) => ({
              type: "ai" as const,
              id: String(index),
              content: "answer",
              usage_metadata: {
                input_tokens: total_tokens,
                output_tokens: 0,
                total_tokens,
              },
            })),
          })?.totalTokens,
        };
      },
      { initialProps: "idle", wrapper: createWrapper(client) },
    );
    try {
      await flushFrames();
      expect(result.current).toMatchObject({ total: 100, percentage: 20 });
      rerender("live");
      await flushFrames();
      expect(String(request.mock.calls[1]?.[0])).toContain(
        "include_active=true",
      );
      if (status === "timeout") {
        const signal = request.mock.calls[1]?.[1].signal;
        await advance(44900);
        expect(signal.aborted).toBe(false);
        expect(result.current).toMatchObject({ total: 100, percentage: 20 });
        await advance(200);
        expect(signal.aborted).toBe(true);
      }
      const expected = {
        total: status === 200 ? 175 : 140,
        percentage: status === 200 ? 35 : status === 404 ? undefined : 20,
      };
      const live = result.current;
      rerender("disconnected");
      await flushFrames();
      expect(request).toHaveBeenCalledTimes(2);
      expect([live, result.current]).toMatchObject([expected, expected]);
      rerender("settled");
      await flushFrames();
      expect(request).toHaveBeenCalledTimes(3);
      expect(String(request.mock.calls[2]?.[0])).not.toContain(
        "include_active",
      );
      expect(result.current).toMatchObject(expected);
      settle(new Response(null, { status: 503 }));
      await flushFrames();
      expect(result.current).toMatchObject(expected);
      await advance(3001);
      expect(result.current).toMatchObject(expected);
      await act(async () => {
        await result.current.refetch();
      });
      await flushFrames();
      expect(result.current).toMatchObject({ total: 190, percentage: 38 });
      // Opening context again must not discard a confirmed aggregate.
      await act(async () => {
        await result.current.refetch();
      });
      await flushFrames();
      expect(request).toHaveBeenCalledTimes(6);
      expect(result.current).toMatchObject({ total: 190, percentage: 38 });
    } finally {
      unmount();
      client.clear();
    }
  },
);

test("refreshes equal totals and accepts a lower breakdown only after settling", async () => {
  const client = new QueryClient();
  const snapshot = (input: number, output: number, context = 60) =>
    Response.json({
      thread_id: "thread-1",
      context_usage: { token_count: context },
      total_input_tokens: input,
      total_output_tokens: output,
      total_tokens: input + output,
    });
  const request = rs
    .fn()
    .mockResolvedValueOnce(snapshot(90, 30))
    .mockResolvedValueOnce(snapshot(90, 30, 95))
    .mockResolvedValueOnce(snapshot(0, 0))
    .mockResolvedValueOnce(snapshot(75, 25))
    .mockReturnValueOnce(new Promise(() => undefined))
    .mockResolvedValueOnce(snapshot(85, 25));
  rs.stubGlobal("fetch", request);
  const { result, rerender, unmount } = renderHook(
    ({ active, tracking }) =>
      useThreadTokenUsage("thread-1", {
        active,
        tracking,
        settledRunId: active ? undefined : "run-1",
      }),
    {
      initialProps: { active: true, tracking: true },
      wrapper: createWrapper(client),
    },
  );
  try {
    await flushFrames();
    expect(result.current.data?.context_usage?.token_count).toBe(60);
    await advance(5001);
    expect(result.current.data?.context_usage?.token_count).toBe(95);
    rerender({ active: false, tracking: true });
    await flushFrames();
    expect(result.current.data).toMatchObject({
      total_input_tokens: 90,
      total_output_tokens: 30,
      total_tokens: 120,
    });
    expect(result.current.headerUsage).toEqual({
      inputTokens: 90,
      outputTokens: 30,
      totalTokens: 120,
    });
    await act(async () => {
      await rs.advanceTimersByTimeAsync(3001);
    });
    expect(result.current.data).toMatchObject({
      total_input_tokens: 75,
      total_output_tokens: 25,
      total_tokens: 100,
    });
    expect(result.current.headerUsage).toEqual({
      inputTokens: 75,
      outputTokens: 25,
      totalTokens: 100,
    });
    // A new submit starts but fails before the SDK receives run metadata.
    rerender({ active: true, tracking: true });
    rerender({ active: false, tracking: true });
    await act(async () => {
      await rs.advanceTimersByTimeAsync(10000);
    });
    expect(request).toHaveBeenCalledTimes(6);
    expect(result.current.data?.total_tokens).toBe(110);
  } finally {
    unmount();
    client.clear();
  }
});

test("aborts an initial idle read and discards pending rechecks on a new run, navigation or unmount", async () => {
  const client = new QueryClient();
  let finish!: (value: Response) => void;
  const idle = new Promise<Response>((resolve) => {
    finish = resolve;
  });
  const request = rs
    .fn()
    .mockReturnValueOnce(idle)
    .mockImplementation(async () =>
      Response.json({ thread_id: "a", total_tokens: 100 }),
    );
  rs.stubGlobal("fetch", request);
  const { result, rerender, unmount } = renderHook(
    ([threadId, active, settledRunId]: [string, boolean, string]) =>
      useThreadTokenUsage(threadId, { active, settledRunId }),
    {
      initialProps: ["a", false, ""] as [string, boolean, string],
      wrapper: createWrapper(client),
    },
  );
  rerender(["a", true, ""]);
  await flushFrames();
  expect(request.mock.calls[0]?.[1].signal.aborted).toBe(true);
  finish(Response.json({ thread_id: "a", total_tokens: 999 }));
  await flushFrames();
  expect(result.current.data?.total_tokens).toBe(100);
  rerender(["a", false, "one"]);
  await flushFrames();
  rerender(["a", true, "one"]);
  await act(async () => {
    await rs.advanceTimersByTimeAsync(3500);
  });
  expect(request).toHaveBeenCalledTimes(4);
  rerender(["a", false, "two"]);
  await flushFrames();
  request.mockImplementation(() => new Promise(() => undefined));
  rerender(["b", true, ""]);
  expect(result.current.data).toBeUndefined();
  await act(async () => {
    await rs.advanceTimersByTimeAsync(3500);
  });
  expect(request).toHaveBeenCalledTimes(6);
  unmount();
  expect(request.mock.calls[5]?.[1].signal.aborted).toBe(true);
  client.clear();
});

test.each(["navigation", "unmount", "tracking disabled"])(
  "the old settlement timer cannot interrupt a fresh context read after %s",
  async (mode) => {
    const client = new QueryClient();
    const request = rs
      .fn()
      .mockImplementation(async () =>
        Response.json({ thread_id: "a", total_tokens: 140 }),
      );
    rs.stubGlobal("fetch", request);
    const wrapper = createWrapper(client);
    const view = renderHook(
      ({ id, active, tracking }) =>
        useThreadTokenUsage(id, {
          active,
          tracking,
          settledRunId: active || id !== "a" ? undefined : "one",
        }),
      { initialProps: { id: "a", active: true, tracking: true }, wrapper },
    );
    await flushFrames();
    view.rerender({ id: "a", active: false, tracking: true });
    await flushFrames();
    expect(request).toHaveBeenCalledTimes(2);
    await advance(1000);
    if (mode === "navigation") {
      request.mockResolvedValueOnce(
        Response.json({ thread_id: "b", total_tokens: 200 }),
      );
      view.rerender({ id: "b", active: false, tracking: true });
    }
    if (mode === "tracking disabled")
      view.rerender({ id: "a", active: false, tracking: false });
    if (mode === "unmount") view.unmount();
    await flushFrames();
    let finish!: (value: Response) => void;
    request.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    );
    // Return to the same query key before the old timer would have fired.
    const next = renderHook(
      () =>
        useThreadTokenUsage("a", {
          active: true,
          activeRunId: "two",
          tracking: mode !== "tracking disabled",
        }),
      { wrapper },
    );
    try {
      await flushFrames();
      const count = request.mock.calls.length;
      const latest = request.mock.calls[count - 1]!;
      expect(String(latest[0])).toContain("/a/token-usage");
      expect(String(latest[0]).includes("include_active=true")).toBe(
        mode !== "tracking disabled",
      );
      const signal = latest[1].signal as AbortSignal;
      expect(signal.aborted).toBe(false);
      await advance(2100);
      expect(signal.aborted).toBe(false);
      expect(request).toHaveBeenCalledTimes(count);
      finish(
        Response.json({
          thread_id: "a",
          total_tokens: 170,
          context_usage: { token_count: 71 },
        }),
      );
      await advance(10);
      expect(next.result.current.headerUsage?.totalTokens).toBe(170);
      expect(next.result.current.data?.context_usage?.token_count).toBe(71);
    } finally {
      next.unmount();
      if (mode !== "unmount") view.unmount();
      client.clear();
    }
  },
);

test("stale inputs do not supersede an unavailable native reconnect", async () => {
  window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
  streamMockState.isLoading = true;
  apiMockState.listRuns.mockResolvedValue([]);
  apiMockState.inputsActiveRunId = "old";
  const { result, rerender, unmount } = renderThread("thread-1", "account");
  await advance(100);
  act(() => {
    window.sessionStorage.removeItem("lg:stream:thread-1");
    streamMockState.options?.onCustomEvent?.(
      new RunStreamUnavailable("thread-1", "run-active"),
    );
    streamMockState.isLoading = false;
  });
  rerender({ activeThreadId: "thread-1" });
  await advance(100);
  expect(result.current.canSendInput).toBe(false);
  expect(streamMockState.joinStream).not.toHaveBeenCalled();
  apiMockState.listRuns.mockResolvedValue([
    ACTIVE_RUN,
    { ...ACTIVE_RUN, run_id: "old", status: "success" },
  ]);
  await advance(2001);
  expect(result.current.activeRunId).toBe("run-active");
  expect(result.current.tokenUsageRun.active).toBe(true);
  apiMockState.listRuns.mockResolvedValue([
    { ...ACTIVE_RUN, status: "success" },
  ]);
  await advance(2001);
  expect(result.current.tokenUsageRun.settledRunId).toBe("run-active");
  expect(streamMockState.joinStream).not.toHaveBeenCalled();
  unmount();
});

test("settles a native reconnect when status precedes SDK history and inputs lag", async () => {
  window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
  streamMockState.isLoading = true;
  apiMockState.listRuns.mockResolvedValue([]);
  apiMockState.inputsActiveRunId = "run-active";
  const { result, queryClient, rerender, unmount } = renderThread(
    "thread-1",
    "account",
  );
  await advance(100);
  expect(result.current.activeRunId).toBe("run-active");
  const ended = [{ ...ACTIVE_RUN, status: "success" }] as Run[];
  apiMockState.listRuns.mockResolvedValue(ended);
  act(() => {
    queryClient.setQueryData(["thread", "thread-1"], ended);
  });
  await advance(1);
  // SDK history may take longer than the final usage recheck.
  expect(result.current.tokenUsageRun).toEqual({
    active: false,
    settledRunId: "run-active",
  });
  await advance(3500);
  expect(result.current.tokenUsageRun.active).toBe(false);
  act(() => {
    window.sessionStorage.removeItem("lg:stream:thread-1");
    streamMockState.options?.onFinish?.(
      { values: { messages: [], artifacts: [], title: "Done" } },
      ACTIVE_RUN_META,
    );
    streamMockState.isLoading = false;
  });
  rerender({ activeThreadId: "thread-1" });
  await flushFrames();
  expect(result.current.tokenUsageRun.settledRunId).toBe("run-active");
  expect(streamMockState.joinStream).not.toHaveBeenCalled();
  unmount();
});

test("rechecks a new chat that binds its ID and finishes in one render", async () => {
  const client = new QueryClient();
  let total = 100;
  const request = rs.fn(async () =>
    Response.json({ thread_id: "new", total_tokens: total }),
  );
  rs.stubGlobal("fetch", request);
  const { result, rerender, unmount } = renderHook(
    (bound: boolean) =>
      useThreadTokenUsage(bound ? "new" : undefined, {
        settledRunId: bound ? "first" : undefined,
      }),
    { initialProps: false, wrapper: createWrapper(client) },
  );
  try {
    rerender(true);
    await advance(100);
    expect(result.current.data?.total_tokens).toBe(100);
    total = 160;
    await advance(3100);
    expect(result.current.data?.total_tokens).toBe(160);
    expect(request).toHaveBeenCalledTimes(2);
  } finally {
    unmount();
    client.clear();
  }
});

test.each(["empty", "offline", "applied receipt"])(
  "accepts a freshly dispatched successor from Inputs with %s runs",
  async (mode) => {
    if (mode === "offline")
      apiMockState.listRuns.mockRejectedValue(new Error("offline"));
    else if (mode === "applied receipt") {
      const original = fetch;
      rs.stubGlobal(
        "fetch",
        rs.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          if (requestURL(input).pathname.endsWith("/inputs"))
            return Response.json({
              active_run_id: "next",
              items: [
                {
                  id: "queued",
                  target_run_id: "run-active",
                  run_id: "next",
                  mode: "queue",
                  status: "applied",
                  text: "next",
                  message_id: "queued",
                  created_at: "2026-12-14T00:00:00Z",
                },
              ],
            });
          return original(input, init);
        }),
      );
    } else apiMockState.listRuns.mockResolvedValue([]);
    streamMockState.isLoading = true;
    window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    apiMockState.inputsActiveRunId = "next";
    const { result, rerender, unmount } = renderThread("thread-1", "account");
    try {
      await advance(1200);
      expect(result.current.canSendInput).toBe(false);
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/inputs"),
        expect.anything(),
      );
      if (mode === "applied receipt")
        apiMockState.listRuns.mockResolvedValue([
          { ...ACTIVE_RUN, status: "success" },
        ]);
      act(() => {
        window.sessionStorage.removeItem("lg:stream:thread-1");
        streamMockState.options?.onFinish?.(
          { values: { artifacts: [], messages: [], title: "done" } },
          ACTIVE_RUN_META,
        );
        streamMockState.isLoading = false;
      });
      rerender({ activeThreadId: "thread-1" });
      await advance(2100);
      expect(result.current.activeRunId).toBe("next");
      expect(result.current.canSendInput).toBe(true);
      expect(streamMockState.joinStream).toHaveBeenCalledTimes(1);
      expect(streamMockState.joinStream).toHaveBeenCalledWith("next");
    } finally {
      unmount();
    }
  },
);

test.each(["runs", "inputs"])(
  "retires an in-flight initial %s read at a native terminal boundary",
  async (source) => {
    window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    streamMockState.isLoading = true;
    const original = fetch;
    let release!: () => void;
    const delayed = new Promise<void>((resolve) => {
      release = resolve;
    });
    let inputs = 0;
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        if (
          source === "inputs" &&
          requestURL(input).pathname.endsWith("/inputs") &&
          ++inputs === 1
        ) {
          await delayed;
          return Response.json({ active_run_id: "old", items: [] });
        }
        return original(input, init);
      },
    );
    if (source === "runs") {
      apiMockState.listRuns.mockImplementationOnce(async () => {
        await delayed;
        return [ACTIVE_RUN];
      });
      apiMockState.listRuns.mockResolvedValue([
        { ...ACTIVE_RUN, run_id: "next" },
      ]);
    } else apiMockState.listRuns.mockResolvedValue([]);
    const { result, rerender, unmount } = renderThread("thread-1", "account");
    try {
      await advance(100);
      if (source === "inputs") expect(inputs).toBe(1);
      act(() => {
        window.sessionStorage.removeItem("lg:stream:thread-1");
        streamMockState.options?.onFinish?.(
          { values: { artifacts: [], messages: [], title: "done" } },
          ACTIVE_RUN_META,
        );
        streamMockState.isLoading = false;
      });
      rerender({ activeThreadId: "thread-1" });
      await advance(100);
      act(release);
      await advance(100);
      expect(result.current.activeRunId).toBe(
        source === "runs" ? "next" : undefined,
      );
      expect(streamMockState.joinStream).not.toHaveBeenCalledWith("old");
    } finally {
      unmount();
    }
  },
);

test("replaces a pending live usage read across an active to active handoff without AbortSignal.any", async () => {
  const any = Object.getOwnPropertyDescriptor(AbortSignal, "any");
  Reflect.deleteProperty(AbortSignal, "any");
  const client = new QueryClient();
  const original = fetch;
  let resolve!: (value: Response) => void;
  const slow = new Promise<Response>((done) => {
    resolve = done;
  });
  let firstSignal: AbortSignal | null | undefined;
  rs.stubGlobal(
    "fetch",
    async (input: RequestInfo | URL, init?: RequestInit) => {
      if (!requestURL(input).pathname.endsWith("/token-usage"))
        return original(input, init);
      if (!firstSignal) {
        firstSignal = init?.signal;
        return slow;
      }
      return Response.json({ thread_id: "thread-1", total_tokens: 180 });
    },
  );
  window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
  streamMockState.isLoading = true;
  const { result, unmount } = renderHook(
    () => {
      const stream = useThreadStream({
        threadId: "thread-1",
        context: DEFAULT_LOCAL_SETTINGS.context,
      });
      return useThreadTokenUsage("thread-1", stream.tokenUsageRun);
    },
    { wrapper: createWrapper(client) },
  );
  try {
    await advance(100);
    act(() =>
      streamMockState.options?.onCustomEvent?.(
        new RunStreamUnavailable("thread-1", "run-active"),
      ),
    );
    await advance(100);
    expect(firstSignal?.aborted).toBe(false);
    const runs = [
      { ...ACTIVE_RUN, run_id: "next" },
      { ...ACTIVE_RUN, status: "success" },
    ] as Run[];
    apiMockState.listRuns.mockResolvedValue(runs);
    act(() => {
      client.setQueryData(["thread", "thread-1"], runs);
    });
    await advance(100);
    expect(firstSignal?.aborted).toBe(true);
    resolve(Response.json({ thread_id: "thread-1", total_tokens: 111 }));
    await advance(100);
    expect(result.current.data?.total_tokens).toBe(180);
  } finally {
    if (any) Object.defineProperty(AbortSignal, "any", any);
    unmount();
    client.clear();
  }
});

test("rechecks a finished run when tracking configuration arrives late", async () => {
  const client = new QueryClient();
  let total = 120;
  rs.stubGlobal("fetch", async () =>
    Response.json({ thread_id: "a", total_tokens: total }),
  );
  const { result, rerender, unmount } = renderHook(
    ({ active, tracking }) =>
      useThreadTokenUsage("a", {
        active,
        tracking,
        settledRunId: active ? undefined : "done",
      }),
    {
      initialProps: { active: true, tracking: false },
      wrapper: createWrapper(client),
    },
  );
  await flushFrames();
  rerender({ active: false, tracking: false });
  await advance(1000);
  rerender({ active: false, tracking: true });
  await advance(1000);
  expect(result.current.data?.total_tokens).toBe(120);
  total = 160;
  await advance(3001);
  expect(result.current.data?.total_tokens).toBe(160);
  unmount();
  client.clear();
});

test("tracking off keeps settled context reads without active polls or a recheck", async () => {
  const client = new QueryClient();
  const request = rs
    .fn()
    .mockResolvedValueOnce(Response.json({ thread_id: "a" }))
    .mockResolvedValueOnce(
      Response.json({ thread_id: "a", context_usage: { token_count: 30 } }),
    );
  rs.stubGlobal("fetch", request);
  const any = Object.getOwnPropertyDescriptor(AbortSignal, "any");
  Reflect.deleteProperty(AbortSignal, "any");
  try {
    const { result, rerender, unmount } = renderHook(
      (active) =>
        useThreadTokenUsage("a", {
          active,
          tracking: false,
          settledRunId: active ? undefined : "one",
        }),
      { initialProps: true, wrapper: createWrapper(client) },
    );
    await act(async () => {
      await rs.advanceTimersByTimeAsync(10000);
    });
    expect(request).toHaveBeenCalledTimes(1);
    rerender(false);
    await act(async () => {
      await rs.advanceTimersByTimeAsync(10000);
    });
    expect(result.current.data?.context_usage?.token_count).toBe(30);
    expect(request).toHaveBeenCalledTimes(2);
    for (const [url] of request.mock.calls)
      expect(String(url)).not.toContain("include_active");
    unmount();
  } finally {
    if (any) Object.defineProperty(AbortSignal, "any", any);
    client.clear();
  }
});
