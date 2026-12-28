import type { Run } from "@langchain/langgraph-sdk";
import { afterEach, beforeEach, expect, rs, test } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, renderHook } from "@testing-library/react";
import {
  createElement,
  StrictMode,
  useLayoutEffect,
  type ReactNode,
} from "react";

import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { DEFAULT_LOCAL_SETTINGS } from "@/core/settings/local";
import { useThreadStream } from "@/core/threads/hooks";

// Drives the real SDK useStream (not a mock) so the test pins the SDK
// behavior the hook relies on: one same-tab reconnect from the lg:stream
// pointer, a pointer that survives a failed join, and an onFinish callback
// that runs inside the stream's try.

const clientMockState = rs.hoisted(() => ({
  getHistory: rs.fn(
    async (
      _threadId: string,
      _options?: { limit?: number; signal?: AbortSignal },
    ) => [] as unknown[],
  ),
  joinStream: rs.fn(),
  listRuns: rs.fn(
    async (_threadId: string, _options?: { signal?: AbortSignal }) =>
      [] as Run[],
  ),
  stream: rs.fn(),
}));

const toastMockState = rs.hoisted(() => ({ error: rs.fn() }));

rs.mock("sonner", () => ({
  toast: Object.assign(rs.fn(), { error: toastMockState.error }),
}));

rs.mock("@/core/api", () => ({
  getAPIClient: () => ({
    runs: {
      cancel: async () => undefined,
      joinStream: clientMockState.joinStream,
      list: clientMockState.listRuns,
      stream: clientMockState.stream,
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
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const rendered = renderHook(
    () =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId: "thread-1",
        onFinish,
      }),
    { wrapper: createWrapper(queryClient) },
  );
  return { queryClient, ...rendered };
}

beforeEach(() => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  window.sessionStorage.clear();
  clientMockState.listRuns.mockReset();
  clientMockState.listRuns.mockResolvedValue([ACTIVE_RUN]);
  clientMockState.joinStream.mockReset();
  clientMockState.stream.mockReset();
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

function historySignals() {
  return clientMockState.getHistory.mock.calls.map(
    ([, options]) => options?.signal,
  );
}

function holdHistoryUntilAborted() {
  clientMockState.getHistory.mockImplementation(
    (_threadId, options) =>
      new Promise((_resolve, reject) => {
        options?.signal?.addEventListener("abort", () =>
          reject(new DOMException("AbortError", "AbortError")),
        );
      }),
  );
}

test("leaving a chat aborts its history read in the commit that changes the URL", async () => {
  clientMockState.listRuns.mockResolvedValue([]);
  holdHistoryUntilAborted();
  const abortedInCommit: Array<boolean | undefined> = [];

  function Chat() {
    useThreadStream({
      context: DEFAULT_LOCAL_SETTINGS.context,
      threadId: "thread-1",
    });
    return null;
  }
  function Url({ path }: { path: string }) {
    useLayoutEffect(() => {
      if (path !== "/bot") return;
      abortedInCommit.push(historySignals()[0]?.aborted);
    }, [path]);
    return null;
  }
  const Wrapper = createWrapper(new QueryClient());
  const view = (path: string) =>
    createElement(
      Wrapper,
      null,
      createElement(Url, { path }),
      path === "/chat" ? createElement(Chat) : null,
    );

  const { rerender, unmount } = render(view("/chat"));
  await flushFrames();
  expect(historySignals()).toHaveLength(1);
  expect(historySignals()[0]?.aborted).toBe(false);

  rerender(view("/bot"));
  await flushFrames();

  expect(abortedInCommit).toEqual([true]);
  expect(toastMockState.error).not.toHaveBeenCalled();
  unmount();
});

test("a stream that ends after its chat was left reads no live history", async () => {
  let endStream!: () => void;
  clientMockState.joinStream.mockImplementation(async function* () {
    yield { event: "values", data: { messages: [] } };
    await new Promise<void>((resolve) => {
      endStream = resolve;
    });
  });
  window.sessionStorage.setItem("lg:stream:thread-1", "run-active");

  const { unmount } = renderThread();
  await flushFrames();
  expect(clientMockState.getHistory).toHaveBeenCalledTimes(1);

  unmount();
  endStream();
  await flushFrames();

  expect(
    historySignals()
      .slice(1)
      .every((signal) => signal?.aborted),
  ).toBe(true);
  expect(toastMockState.error).not.toHaveBeenCalled();
});

test("a remounted chat keeps a live history read", async () => {
  clientMockState.listRuns.mockResolvedValue([]);
  const Wrapper = createWrapper(new QueryClient());
  function Chat() {
    useThreadStream({
      context: DEFAULT_LOCAL_SETTINGS.context,
      threadId: "thread-1",
    });
    return null;
  }
  const { unmount } = render(
    createElement(
      StrictMode,
      null,
      createElement(Wrapper, null, createElement(Chat)),
    ),
  );
  await flushFrames();

  expect(historySignals()).toHaveLength(2);
  expect(historySignals().every((signal) => signal?.aborted === false)).toBe(
    true,
  );
  expect(toastMockState.error).not.toHaveBeenCalled();
  unmount();
});

test("a run submission keeps its own signal when the chat is left", async () => {
  clientMockState.listRuns.mockResolvedValue([]);
  clientMockState.stream.mockImplementation(async function* () {
    yield { event: "values", data: { messages: [] } };
    await new Promise<void>(() => undefined);
  });
  const streamSignal = (call: number) =>
    clientMockState.stream.mock.calls[call]?.[2]?.signal as
      | AbortSignal
      | undefined;
  let submit!: ReturnType<typeof useThreadStream>["thread"]["submit"];
  const abortedInCommit: Array<boolean | undefined> = [];

  function Chat() {
    const { thread } = useThreadStream({
      context: DEFAULT_LOCAL_SETTINGS.context,
      threadId: "thread-1",
    });
    submit = thread.submit;
    return null;
  }
  function Url({ path }: { path: string }) {
    useLayoutEffect(() => {
      if (path === "/bot") abortedInCommit.push(streamSignal(0)?.aborted);
    }, [path]);
    return null;
  }
  const Wrapper = createWrapper(new QueryClient());
  const view = (path: string) =>
    createElement(
      Wrapper,
      null,
      createElement(Url, { path }),
      path === "/chat" ? createElement(Chat) : null,
    );

  const first = render(view("/chat"));
  await flushFrames();
  act(() => void submit({ messages: [] }));
  await flushFrames();
  first.rerender(view("/bot"));
  await flushFrames();
  expect(abortedInCommit).toEqual([false]);
  expect(streamSignal(0)?.aborted).toBe(true);
  first.unmount();

  const second = render(view("/chat"));
  await flushFrames();
  const submitAfterLeaving = submit;
  second.unmount();
  void submitAfterLeaving({ messages: [] });
  await flushFrames();
  expect(clientMockState.stream).toHaveBeenCalledTimes(2);
  expect(streamSignal(1)?.aborted).toBe(false);
});

test("a runs read that answers after the chat was left fills no cache", async () => {
  let answer!: (runs: Run[]) => void;
  clientMockState.listRuns.mockImplementation(
    () =>
      new Promise<Run[]>((resolve) => {
        answer = resolve;
      }),
  );
  const { queryClient, unmount } = renderThread();
  await flushFrames();
  const signal = clientMockState.listRuns.mock.calls[0]?.[1]?.signal;
  expect(signal?.aborted).toBe(false);

  unmount();
  answer([ACTIVE_RUN]);
  await flushFrames();

  expect(signal?.aborted).toBe(true);
  expect(queryClient.getQueryData(["thread", "thread-1"])).toBeUndefined();
});

test("a cancelled runs refresh is read again when the chat reopens", async () => {
  clientMockState.listRuns.mockResolvedValue([]);
  clientMockState.joinStream.mockImplementation(async function* () {
    yield { event: "values", data: { messages: [] } };
  });
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  const open = () =>
    renderHook(
      () =>
        useThreadStream({
          context: DEFAULT_LOCAL_SETTINGS.context,
          threadId: "thread-1",
        }),
      { wrapper: createWrapper(queryClient) },
    );
  const first = open();
  await flushFrames();
  expect(clientMockState.listRuns).toHaveBeenCalledTimes(1);

  clientMockState.listRuns.mockImplementation(
    () => new Promise(() => undefined),
  );
  act(() => {
    void queryClient.invalidateQueries({ queryKey: ["thread", "thread-1"] });
  });
  await flushFrames();
  expect(clientMockState.listRuns).toHaveBeenCalledTimes(2);
  first.unmount();
  await flushFrames();
  expect(queryClient.getQueryState(["thread", "thread-1"])).toMatchObject({
    status: "success",
    fetchStatus: "idle",
    isInvalidated: true,
  });

  clientMockState.listRuns.mockResolvedValue([ACTIVE_RUN]);
  const second = open();
  await flushFrames();
  expect(clientMockState.listRuns).toHaveBeenCalledTimes(3);
  expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
  expect(clientMockState.joinStream.mock.calls[0]?.[1]).toBe("run-active");
  second.unmount();
});
