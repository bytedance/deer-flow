import type { Run } from "@langchain/langgraph-sdk";
import { afterEach, beforeEach, expect, rs, test } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";

import { getAPIClient } from "@/core/api/api-client";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { DEFAULT_LOCAL_SETTINGS } from "@/core/settings/local";
import { useThreadStream } from "@/core/threads/hooks";

// Drives the real SDK useStream (not a mock) so the test pins the SDK
// behavior the hook relies on: one same-tab reconnect from the lg:stream
// pointer, a pointer that survives a failed join, and an onFinish callback
// that runs inside the stream's try.

const clientMockState = rs.hoisted(() => ({
  getHistory: rs.fn(async () => [] as unknown[]),
  stream: rs.fn(),
  joinStream: rs.fn(),
  listRuns: rs.fn(async () => [] as Run[]),
}));

const toastMockState = rs.hoisted(() => ({ error: rs.fn() }));

rs.mock("sonner", () => ({
  toast: Object.assign(rs.fn(), { error: toastMockState.error }),
}));

rs.mock("@/core/api", () => ({
  getAPIClient: () => ({
    runs: {
      cancel: async () => undefined,
      stream: clientMockState.stream,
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
  clientMockState.stream.mockReset();
  clientMockState.joinStream.mockReset();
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

test.each(["offline", "local", "refused", "six drops", "restart"])(
  "handles a disconnect during a submitted reply (%s)",
  async (mode) => {
    clientMockState.listRuns.mockResolvedValue([]);
    const runs = getAPIClient(true).runs;
    clientMockState.stream.mockImplementation(runs.stream.bind(runs));
    clientMockState.joinStream.mockImplementation(runs.joinStream.bind(runs));

    const requests: (string | null)[] = [];
    const otherFetch = globalThis.fetch;
    let offline = false;
    rs.spyOn(window.navigator, "onLine", "get").mockImplementation(
      () => !offline && mode !== "local",
    );
    const drops = mode === "six drops" ? 6 : 1;
    let part = 0;
    let controller!: ReadableStreamDefaultController<Uint8Array>;
    rs.stubGlobal("fetch", async (url: string, init: RequestInit) => {
      const { pathname } = new URL(url, window.location.origin);
      if (mode === "restart" && pathname.endsWith("/runs/run-active")) {
        return Response.json({ ...ACTIVE_RUN, status: "error" });
      }
      if (!pathname.endsWith("/stream")) {
        return otherFetch(url, init);
      }
      const cursor = new Headers(init.headers).get("Last-Event-ID");
      requests.push(init.method === "POST" ? "send" : cursor);
      if (offline || (mode === "refused" && requests.length === 2)) {
        throw new TypeError("Failed to fetch");
      }
      if (mode === "restart" && init.method !== "POST") {
        return Response.json(
          {
            detail:
              "Run run-active is not active on this worker and cannot be streamed",
          },
          { status: 409 },
        );
      }
      part += 1;
      const body = new ReadableStream<Uint8Array>({
        start(stream) {
          controller = stream;
          const data = [
            { id: "answer", type: "ai", content: String(part) },
            {},
          ];
          const frame = `id: ${part}-0\nevent: messages\ndata: ${JSON.stringify(data)}\n\n`;
          stream.enqueue(new TextEncoder().encode(frame));
          if (part > drops) stream.close();
        },
      });
      return new Response(body, {
        headers: {
          "Content-Type": "text/event-stream",
          "Content-Location": "/threads/thread-1/runs/run-active",
        },
      });
    });

    const { result, unmount } = renderThread();
    await flushFrames();
    await act(async () => {
      await result.current.sendMessage("thread-1", {
        text: "Count",
        files: [],
      });
      await rs.advanceTimersByTimeAsync(100);
    });
    for (let i = 1; i <= drops; i++) {
      expect(result.current.thread.messages.at(-1)?.content).toBe(
        "1234567".slice(0, i),
      );
      offline = mode === "offline";
      act(() => controller.error(new TypeError("connection interrupted")));
      await flushFrames();
      if (mode === "refused") expect(requests).toHaveLength(2);
      if (offline) {
        offline = false;
        window.dispatchEvent(new Event("online"));
      }
      await act(async () => {
        await rs.advanceTimersByTimeAsync(1000);
      });
    }

    if (mode === "restart") {
      expect(requests).toEqual(["send", "1-0"]);
      expect(toastMockState.error).toHaveBeenCalledWith(
        "connection interrupted",
      );
      expect(result.current.thread.isLoading).toBe(false);
      unmount();
      return;
    }

    expect(requests).toEqual([
      "send",
      ...(mode === "offline" || mode === "refused" ? ["1-0"] : []),
      ...Array.from({ length: drops }, (_, i) => `${i + 1}-0`),
    ]);
    expect(result.current.thread.messages.at(-1)?.content).toBe(
      drops === 6 ? "1234567" : "12",
    );
    expect(result.current.thread.isLoading).toBe(false);
    unmount();
  },
);
