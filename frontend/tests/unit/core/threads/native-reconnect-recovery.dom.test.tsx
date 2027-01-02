import type { Run } from "@langchain/langgraph-sdk";
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  rs,
  test,
} from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, renderHook } from "@testing-library/react";
import {
  createElement,
  StrictMode,
  useLayoutEffect,
  type ReactNode,
} from "react";

import { getAPIClient } from "@/core/api/api-client";
import { AuthQueryScopeContext } from "@/core/auth/query-scope";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { DEFAULT_LOCAL_SETTINGS } from "@/core/settings/local";
import { useThreadStream } from "@/core/threads/hooks";

// Drives the real SDK useStream (not a mock) so the test pins the SDK
// behavior the hook relies on: one same-tab reconnect from the lg:stream
// pointer, a pointer that survives a failed join, and an onFinish callback
// that runs inside the stream's try.

const NOT_ON_THIS_WORKER = {
  detail: "Run run-1 is not active on this worker and cannot be streamed",
};

const clientMockState = rs.hoisted(() => ({
  cancel: rs.fn(async (..._args: unknown[]): Promise<void> => undefined),
  createThread: rs.fn(),
  getHistory: rs.fn(
    async (
      _threadId: string,
      _options?: { limit?: number; signal?: AbortSignal },
    ) => [] as unknown[],
  ),
  getRun: rs.fn(),
  joinStream: rs.fn(),
  listRuns: rs.fn(
    async (_threadId: string, _options?: { signal?: AbortSignal }) =>
      [] as Run[],
  ),
  stream: rs.fn(),
}));

const toastMockState = rs.hoisted(() => ({ error: rs.fn() }));

rs.mock("sonner", () => ({
  toast: Object.assign(rs.fn(), {
    error: toastMockState.error,
    warning: rs.fn(),
  }),
}));

rs.mock("@/core/api", () => {
  // The real function returns one client per page, too.
  const client = {
    runs: {
      cancel: clientMockState.cancel,
      get: clientMockState.getRun,
      joinStream: clientMockState.joinStream,
      list: clientMockState.listRuns,
      stream: clientMockState.stream,
    },
    threads: {
      create: clientMockState.createThread,
      getHistory: clientMockState.getHistory,
      getState: async () => ({ values: {} }),
    },
  };
  return { getAPIClient: () => client };
});

const ACTIVE_RUN = {
  run_id: "run-active",
  status: "running",
} as Run;

const THREAD_HEAD = {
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
};

function createWrapper(
  queryClient: QueryClient,
  account: string | null = null,
) {
  return function NativeReconnectTestWrapper({
    children,
  }: {
    children: ReactNode;
  }) {
    return createElement(
      QueryClientProvider,
      { client: queryClient },
      createElement(
        AuthQueryScopeContext.Provider,
        { value: account },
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
  account?: string,
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const rendered = renderHook(
    ({ threadId }) =>
      useThreadStream({
        context: DEFAULT_LOCAL_SETTINGS.context,
        threadId,
        onFinish,
      }),
    {
      wrapper: createWrapper(queryClient, account),
      initialProps: { threadId: "thread-1" as string | undefined },
    },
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
  clientMockState.cancel.mockReset();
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
  clientMockState.getHistory.mockResolvedValue([THREAD_HEAD]);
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

test("leaving a chat aborts its reads in the commit that removes it", async () => {
  clientMockState.getHistory.mockImplementation(
    (_threadId, options) =>
      new Promise((_resolve, reject) => {
        options?.signal?.addEventListener("abort", () =>
          reject(new DOMException("AbortError", "AbortError")),
        );
      }),
  );
  let answerRuns!: (runs: Run[]) => void;
  clientMockState.listRuns.mockImplementation(
    () =>
      new Promise((resolve) => {
        answerRuns = resolve;
      }),
  );
  const abortedInCommit: Array<Array<boolean | undefined>> = [];

  function Chat() {
    useThreadStream({
      context: DEFAULT_LOCAL_SETTINGS.context,
      threadId: "thread-1",
    });
    return null;
  }
  function NextView() {
    useLayoutEffect(() => {
      abortedInCommit.push(historySignals().map((signal) => signal?.aborted));
    }, []);
    return null;
  }
  const queryClient = new QueryClient();
  const Wrapper = createWrapper(queryClient);
  const view = (child: ReactNode) =>
    createElement(StrictMode, null, createElement(Wrapper, null, child));

  const { rerender, unmount } = render(view(createElement(Chat)));
  await flushFrames();
  // Strict Mode mounts twice. Neither read may belong to the discarded mount.
  expect(historySignals()).toHaveLength(2);
  expect(historySignals().some((signal) => signal?.aborted)).toBe(false);

  rerender(view(createElement(NextView)));
  answerRuns([ACTIVE_RUN]);
  await flushFrames();

  expect(abortedInCommit[0]).toEqual([true, true]);
  expect(clientMockState.listRuns.mock.calls[0]?.[1]?.signal?.aborted).toBe(
    true,
  );
  expect(queryClient.getQueryData(["thread", "thread-1"])).toBeUndefined();
  expect(toastMockState.error).not.toHaveBeenCalled();
  unmount();
});

test.each([
  ["joined", "chat"],
  ["submitted", "chat"],
  ["joined", "page"],
  ["submitted", "page"],
])(
  "a %s stream that ends quietly after its %s was left is not a finished run",
  async (kind, left) => {
    let endStream!: () => void;
    async function* untilEnded() {
      yield { event: "values", data: { messages: [] } };
      await new Promise<void>((resolve) => {
        endStream = resolve;
      });
    }
    clientMockState.joinStream.mockImplementation(untilEnded);
    clientMockState.stream.mockImplementation(
      (_threadId, _assistantId, payload) => {
        payload.onRunCreated({ run_id: "run-active", thread_id: "thread-1" });
        return untilEnded();
      },
    );
    clientMockState.getHistory.mockResolvedValue([THREAD_HEAD]);
    if (kind === "joined") {
      window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    } else {
      clientMockState.listRuns.mockResolvedValue([]);
    }
    const onFinish = rs.fn();

    const { result, unmount } = renderThread(onFinish);
    await flushFrames();
    if (kind === "submitted") {
      void result.current.thread.submit({ messages: [] });
      await flushFrames();
    }
    expect(endStream).toBeDefined();
    const reads = historySignals().length;
    const { stream, joinStream } = clientMockState;
    const [call] = (kind === "joined" ? joinStream : stream).mock.calls;
    const hidePage = (persisted: boolean) =>
      window.dispatchEvent(Object.assign(new Event("pagehide"), { persisted }));

    hidePage(true);
    expect(call?.[2]?.signal?.aborted).toBe(false);
    if (left === "chat") unmount();
    else hidePage(false);
    expect(call?.[2]?.signal?.aborted).toBe(true);
    endStream();
    await flushFrames();

    expect(historySignals()).toHaveLength(reads);
    expect(onFinish).not.toHaveBeenCalled();
    // The pointer lets the chat rejoin the run when it is opened again.
    expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe(
      "run-active",
    );
    expect(toastMockState.error).not.toHaveBeenCalled();
    unmount();
  },
);

test.each([
  ["whose history read is still running when its chat is left", "read"],
  ["submitted after its chat was left", "submission"],
])("a run %s is finished", async (_name, late) => {
  clientMockState.listRuns.mockResolvedValue([]);
  const onFinish = rs.fn();
  const { result, unmount } = renderThread(onFinish);
  await flushFrames();
  let answerHistory!: () => void;
  clientMockState.getHistory.mockImplementation(
    (_threadId, options) =>
      new Promise((resolve, reject) => {
        const abort = () =>
          reject(new DOMException("AbortError", "AbortError"));
        if (options?.signal?.aborted) abort();
        options?.signal?.addEventListener("abort", abort);
        answerHistory = () => resolve([THREAD_HEAD]);
      }),
  );
  clientMockState.stream.mockImplementation(async function* () {
    yield { event: "values", data: { messages: [] } };
  });
  const { submit } = result.current.thread;

  if (late === "submission") unmount();
  void submit({ messages: [] });
  await flushFrames();
  if (late === "read") unmount();
  answerHistory();
  await flushFrames();

  expect(clientMockState.stream).toHaveBeenCalledTimes(1);
  expect(clientMockState.stream.mock.calls[0]?.[2]?.signal?.aborted).toBe(
    late === "read",
  );
  expect(onFinish).toHaveBeenCalledTimes(1);
  expect(toastMockState.error).not.toHaveBeenCalled();
});

test("only the read that finishes a run survives leaving the chat", async () => {
  clientMockState.listRuns.mockResolvedValue([]);
  clientMockState.stream.mockImplementation(async function* () {
    yield { event: "values", data: { messages: [] } };
  });
  const { result, rerender, unmount } = renderThread();
  await flushFrames();
  void result.current.thread.submit({ messages: [] });
  await flushFrames();
  rerender({ threadId: "thread-2" });
  await flushFrames();
  unmount();

  expect(
    clientMockState.getHistory.mock.calls.map(([threadId, options]) => [
      threadId,
      options?.signal?.aborted,
    ]),
  ).toEqual([
    ["thread-1", true],
    ["thread-1", false],
    ["thread-2", true],
  ]);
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
      if (pathname.endsWith("/state")) {
        return Response.json({ values: { messages: [] } });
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
          const end = part > drops ? "event: end\ndata: null\n\n" : "";
          stream.enqueue(new TextEncoder().encode(frame + end));
          if (end) stream.close();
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

function gapResponse(available: string | null = null) {
  const gap = {
    code: "stream_replay_gap",
    run_id: "run-1",
    requested_event_id: "1-0",
    earliest_available_event_id: available,
    latest_available_event_id: available,
    recovery: "reload_durable_state",
  };
  return new Response(`event: gap\ndata: ${JSON.stringify(gap)}\n\n`, {
    headers: { "Content-Type": "text/event-stream" },
  });
}

// A Gateway that sends "1" for each message, then "2" once it can be reached.
function mockGateway() {
  const gateway = {
    status: "running",
    requests: [] as string[],
    failures: 0,
    down: false,
    cancel: (): Response | Promise<Response> =>
      new Response(null, { status: 202 }),
    // A new run gets its ID once this resolves.
    accepted: Promise.resolve(),
    stateFailures: 0,
    failState: (_signal: AbortSignal): Response | Promise<Response> =>
      new Response("", { status: 503 }),
    emptyPages: 0,
    listFailures: 0,
    readRun: (_signal: AbortSignal) => Promise.resolve(Response.json(run())),
    fail: (_signal?: AbortSignal): Response | Promise<Response> => {
      throw new TypeError("Failed to fetch");
    },
    connection: undefined as unknown as ReadableStreamDefaultController,
    // What the first stream of a run sends before it closes.
    firstAnswer: undefined as string | undefined,
    saved: [] as { type: string; content: unknown }[],
    saveReply() {
      gateway.status = "success";
      gateway.saved.push({ ...reply(), content: "12" });
    },
    cut(text: string) {
      gateway.connection.enqueue(encode(frame(2).split(text)[0] + text));
      gateway.connection.close();
    },
    start() {
      turn += 1;
      input = { messages: [{ id: "q", type: "human", content: "Count" }] };
      gateway.saved.push(...input.messages);
    },
    end() {
      gateway.saveReply();
      gateway.connection.enqueue(encode("event: end\ndata: null\n\n"));
    },
  };
  let turn = 0;
  let input: { messages: ({ id?: string } & (typeof gateway.saved)[0])[] };
  const reply = () => ({ id: `answer-${turn}`, type: "ai", content: "" });
  const encode = (text: string) => new TextEncoder().encode(text);
  const frame = (part: number) =>
    `event: messages\ndata: ${JSON.stringify([
      { ...reply(), content: String(part) },
      {},
    ])}\nid: ${part}-0\n\n`;
  const sse = (text: string, signal?: AbortSignal | null) =>
    new Response(
      new ReadableStream<Uint8Array>({
        start(connection) {
          gateway.connection = connection;
          connection.enqueue(encode(text));
          signal?.addEventListener("abort", () =>
            connection.error(new DOMException("AbortError", "AbortError")),
          );
        },
      }),
      {
        headers: {
          "Content-Type": "text/event-stream",
          "Content-Location": `/threads/thread-1/runs/run-${turn}`,
        },
      },
    );
  const run = () => ({
    run_id: `run-${turn}`,
    status: gateway.status,
    error: gateway.status === "error" ? "The model failed" : undefined,
    kwargs: { input },
  });
  const runs = getAPIClient(true).runs;
  clientMockState.stream.mockImplementation(runs.stream.bind(runs));
  clientMockState.joinStream.mockImplementation(runs.joinStream.bind(runs));
  clientMockState.getRun.mockImplementation(runs.get.bind(runs));
  clientMockState.cancel.mockImplementation(
    runs.cancel.bind(runs) as (..._args: unknown[]) => Promise<void>,
  );
  clientMockState.listRuns.mockImplementation(async () => {
    if (gateway.down) void gateway.fail();
    if (gateway.listFailures > 0) {
      gateway.listFailures -= 1;
      throw new Error("HTTP 503");
    }
    return turn > 0 ? [run() as unknown as Run] : [];
  });
  clientMockState.getHistory.mockImplementation(async () => {
    if (gateway.down) void gateway.fail();
    const values = { messages: [...gateway.saved] };
    return [{ values, next: [], tasks: [], checkpoint: {} }];
  });
  const otherFetch = globalThis.fetch;
  const respond = async (url: string, init: RequestInit) => {
    const { pathname } = new URL(url, window.location.origin);
    if (gateway.down) return gateway.fail();
    if (pathname === "/api/features")
      return Response.json({ run_inputs: true });
    if (pathname.endsWith("/inputs"))
      return Response.json({ items: [], active_run_id: `run-${turn}` });
    if (pathname.endsWith("/cancel")) return gateway.cancel();
    if (pathname.endsWith(`/runs/run-${turn}`))
      return gateway.readRun(init.signal!);
    if (pathname.endsWith("/runs") && init.method !== "POST") {
      return Response.json(await clientMockState.listRuns("thread-1"));
    }
    if (pathname.endsWith("/history")) {
      return Response.json(await clientMockState.getHistory("thread-1"));
    }
    if (pathname.endsWith("/state")) {
      if (gateway.stateFailures > 0) {
        gateway.stateFailures -= 1;
        return gateway.failState(init.signal!);
      }
      return Response.json({ values: { messages: gateway.saved } });
    }
    if (pathname.includes("/messages/page")) {
      const saved = gateway.emptyPages > 0 ? [] : gateway.saved;
      gateway.emptyPages -= 1;
      const data = saved.map((content, index) => ({
        seq: index + 1,
        run_id: `run-${turn}`,
        content,
        metadata: {},
        created_at: "2026-11-27T00:00:00Z",
      }));
      return Response.json({ data, has_more: false, next_before_seq: null });
    }
    if (!pathname.endsWith("/stream")) return otherFetch(url, init);
    if (init.method === "POST") {
      turn += 1;
      gateway.status = "running";
      ({ input } = JSON.parse(init.body as string));
      gateway.saved.push(...input.messages);
      gateway.requests.push("send");
      await gateway.accepted;
      return sse(gateway.firstAnswer ?? frame(1), init.signal);
    }
    const cursor = new Headers(init.headers).get("Last-Event-ID");
    gateway.requests.push(cursor ?? "");
    if (gateway.failures > 0) {
      gateway.failures -= 1;
      return gateway.fail(init.signal!);
    }
    const end =
      gateway.status === "success" ? "event: end\ndata: null\n\n" : "";
    return sse(cursor === "1-0" ? frame(2) + end : frame(1), init.signal);
  };
  rs.stubGlobal("fetch", (url: string, init: RequestInit) => {
    const aborted = new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener("abort", () =>
        reject(new DOMException("AbortError", "AbortError")),
      );
    });
    return Promise.race([respond(url, init), aborted]);
  });
  return gateway;
}

async function send(
  result: { current: ReturnType<typeof useThreadStream> },
  text: string,
) {
  await act(async () => {
    await result.current.sendMessage("thread-1", { text, files: [] });
    await rs.advanceTimersByTimeAsync(100);
  });
}

async function waitSeconds(seconds: number) {
  for (let i = 0; i < seconds; i++) {
    await act(async () => {
      await rs.advanceTimersByTimeAsync(1000);
    });
  }
}

function shownText(result: { current: ReturnType<typeof useThreadStream> }) {
  return result.current.thread.messages.map(({ content }) =>
    typeof content === "string"
      ? content
      : content.map((part) => (part.type === "text" ? part.text : "")).join(""),
  );
}

test.each(["refused", "502", "closed early", "empty response"])(
  "continues each reply where it stopped (%s)",
  async (mode) => {
    const gateway = mockGateway();
    if (mode === "502") gateway.fail = () => new Response("", { status: 502 });
    if (mode === "empty response") {
      gateway.fail = () =>
        new Response("", { headers: { "Content-Type": "text/event-stream" } });
    }
    const onFinish = rs.fn();
    const { result, unmount } = renderThread(onFinish);
    await flushFrames();

    const shown: string[] = [];
    for (const [index, question] of ["First", "Second"].entries()) {
      gateway.requests = [];
      gateway.failures = mode === "closed early" ? 0 : 5;
      await send(result, question);
      expect(shownText(result)).toEqual([...shown, question, "1"]);
      act(() =>
        mode === "closed early"
          ? gateway.connection.close()
          : gateway.connection.error(new TypeError("network error")),
      );
      await waitSeconds(60);

      shown.push(question, "12");
      expect(shownText(result)).toEqual(shown);
      expect(new Set(gateway.requests)).toEqual(new Set(["send", "1-0"]));
      expect(onFinish).toHaveBeenCalledTimes(index);

      await act(async () => {
        gateway.end();
        await rs.advanceTimersByTimeAsync(100);
      });
      expect(shownText(result)).toEqual(shown);
      expect(onFinish).toHaveBeenCalledTimes(index + 1);
    }
    expect(toastMockState.error).not.toHaveBeenCalled();
    unmount();
  },
);

test.each(["finished", "running", "502", "broken event", "missing run"])(
  "shows the saved reply when the stream stays unreachable (%s)",
  async (status) => {
    const gateway = mockGateway();
    gateway.failures = Infinity;
    if (status === "502") {
      gateway.fail = () => new Response("", { status: 502 });
    }
    if (status === "missing run") {
      gateway.readRun = async () => new Response("", { status: 404 });
    }
    if (status === "broken event") {
      gateway.fail = () =>
        new Response("id: 2-0\nevent: messages\ndata: {\n\n", {
          headers: { "Content-Type": "text/event-stream" },
        });
    }
    const { result, unmount } = renderThread();
    await flushFrames();
    await send(result, "Count");
    act(() => gateway.connection.error(new TypeError("network error")));
    const saved = status === "finished" || status === "missing run";
    if (saved) gateway.saveReply();
    await waitSeconds(60);
    // Without its record, nothing says that the reply is whole.
    expect(toastMockState.error).toHaveBeenCalledTimes(
      status === "missing run" ? 1 : 0,
    );
    if (!saved) {
      expect(shownText(result)).toEqual(["Count", "1"]);
      expect(result.current.thread.isLoading).toBe(true);
    }
    if (status === "broken event") {
      expect(gateway.requests).toEqual(["send", "1-0"]);
    }

    if (!saved) gateway.saveReply();
    await waitSeconds(60);
    expect(shownText(result)).toEqual(["Count", "12"]);
    expect(result.current.thread.isLoading).toBe(false);
    // Starting over would add the first part twice.
    expect(new Set(gateway.requests)).toEqual(new Set(["send", "1-0"]));
    unmount();
  },
);

test("loads the reply once an unreachable Gateway is back", async () => {
  const gateway = mockGateway();
  const { result, unmount } = renderThread();
  await flushFrames();
  await send(result, "Count");
  gateway.down = true;
  act(() => gateway.connection.error(new TypeError("network error")));
  await waitSeconds(300);
  expect(shownText(result)).toEqual(["Count", "1"]);

  gateway.saveReply();
  gateway.down = false;
  await waitSeconds(20);
  expect(shownText(result)).toEqual(["Count", "12"]);
  expect(result.current.thread.isLoading).toBe(false);
  expect(new Set(gateway.requests)).toEqual(new Set(["send", "1-0"]));
  expect(toastMockState.error).not.toHaveBeenCalled();
  unmount();
});

test("Stop still cancels the run during the last check", async () => {
  const gateway = mockGateway();
  gateway.failures = Infinity;
  gateway.readRun = rs.fn(() => new Promise<Response>(() => undefined));
  const { result, unmount } = renderThread();
  await flushFrames();
  await send(result, "Count");
  act(() => gateway.connection.error(new TypeError("network error")));
  await waitSeconds(60);
  expect(gateway.readRun).toHaveBeenCalled();

  await act(async () => {
    void result.current.thread.stop();
    await rs.advanceTimersByTimeAsync(100);
  });
  expect(clientMockState.cancel).toHaveBeenCalledTimes(1);
  expect(toastMockState.error).not.toHaveBeenCalled();
  unmount();
});

test.each([
  ["sent", "offline"],
  ["reopened", "refused"],
  ["lost in a gap", "502"],
  ["sent", "never answered"],
  ["polled", "refused"],
])("Stop can be tried again on a reply %s (%s)", async (reply, failure) => {
  const gateway = mockGateway();
  const deadline = new AbortController();
  rs.spyOn(AbortSignal, "timeout").mockReturnValueOnce(deadline.signal);
  if (reply === "polled") gateway.start();
  if (reply === "reopened") {
    gateway.start();
    window.sessionStorage.setItem("lg:stream:thread-1", "run-1");
  }
  if (reply === "lost in a gap") {
    gateway.firstAnswer = await gapResponse().text();
    gateway.stateFailures = 1;
    gateway.failState = () => new Promise(() => undefined);
  }
  const { queryClient, result, unmount } = renderThread();
  await flushFrames();
  if (reply === "polled") {
    clientMockState.getHistory.mockResolvedValue([]);
    act(() => gateway.end());
    gateway.status = "running";
    await flushFrames();
  } else if (reply !== "reopened") await send(result, "Count");
  const shown = shownText(result);
  const stop = async () => {
    act(() => {
      void result.current.thread.stop();
      void result.current.thread.stop();
    });
    await flushFrames();
  };

  const accept = gateway.cancel;
  gateway.cancel = () => {
    if (failure === "offline") throw new TypeError("Failed to fetch");
    if (failure === "refused") {
      const detail = "Run run-1 is not active on this worker";
      return Response.json({ detail }, { status: 409 });
    }
    if (failure === "502") return new Response("", { status: 502 });
    return new Promise(() => undefined);
  };
  await stop();
  if (failure === "never answered") {
    expect(toastMockState.error).not.toHaveBeenCalled();
    deadline.abort();
    await flushFrames();
  }
  expect(toastMockState.error.mock.calls).toEqual([
    [enUS.inputBox.stopUnconfirmed],
  ]);
  expect(result.current.thread.isLoading).toBe(reply !== "polled");
  expect(shownText(result)).toEqual(shown);

  // While the saved messages are slow, they do not render the chat again.
  const respond = globalThis.fetch;
  rs.stubGlobal("fetch", (url: string, init: RequestInit) =>
    url.includes("/messages/page")
      ? new Promise(() => undefined)
      : respond(url, init),
  );
  void queryClient.invalidateQueries();
  await flushFrames();
  gateway.cancel = accept;
  await stop();
  await stop();
  expect(clientMockState.cancel.mock.calls).toEqual([
    ["thread-1", "run-1"],
    ["thread-1", "run-1"],
  ]);
  expect(toastMockState.error).toHaveBeenCalledTimes(1);
  expect(result.current.thread.isLoading).toBe(false);
  unmount();
});

test("Stop is not sent again while an accepted stop waits for a join retry", async () => {
  const gateway = mockGateway();
  const { result, unmount } = renderThread();
  await flushFrames();
  await send(result, "Count");
  gateway.failures = Infinity;
  gateway.fail = () => new Response("", { status: 503 });
  act(() => gateway.connection.error(new TypeError("network error")));
  await waitSeconds(1);
  for (let press = 0; press < 2; press += 1) {
    act(() => void result.current.thread.stop());
    await flushFrames();
    expect(result.current.thread.isLoading).toBe(true);
  }
  expect(clientMockState.cancel).toHaveBeenCalledTimes(1);
  unmount();
});

test("Stop works again when a run is joined again after an accepted stop", async () => {
  const gateway = mockGateway();
  let accept!: () => void;
  gateway.cancel = () =>
    new Promise((resolve) => {
      accept = () => resolve(new Response(null, { status: 202 }));
    });
  const { result, rerender, unmount } = renderThread();
  await flushFrames();
  await send(result, "Count");
  gateway.failures = Infinity;
  gateway.fail = () => new Response("", { status: 503 });
  act(() => gateway.connection.error(new TypeError("network error")));
  await waitSeconds(1);
  act(() => void result.current.thread.stop());
  // The list has no run for the other chat. Coming back, the tab's pointer
  // queues a new join behind the one that still waits.
  clientMockState.listRuns.mockResolvedValue([]);
  rerender({ threadId: "thread-2" });
  await flushFrames();
  rerender({ threadId: "thread-1" });
  await flushFrames();
  gateway.failures = 0;
  accept();
  await waitSeconds(20);
  expect(result.current.thread.isLoading).toBe(true);

  act(() => void result.current.thread.stop());
  await flushFrames();
  accept();
  await flushFrames();
  expect(clientMockState.cancel).toHaveBeenCalledTimes(2);
  expect(result.current.thread.isLoading).toBe(false);
  unmount();
});

test("Stop works while a new chat is created after an accepted stop", async () => {
  mockGateway();
  clientMockState.createThread.mockImplementation(
    ({ signal }: { signal: AbortSignal }) =>
      new Promise((_resolve, reject) => {
        signal.addEventListener("abort", () =>
          reject(new DOMException("AbortError", "AbortError")),
        );
      }),
  );
  const { result, rerender, unmount } = renderThread();
  await flushFrames();
  await send(result, "Count");
  act(() => void result.current.thread.stop());
  await flushFrames();
  rerender({ threadId: undefined });
  await flushFrames();
  await send(result, "Count");
  expect(clientMockState.createThread).toHaveBeenCalledTimes(1);
  expect(result.current.thread.isLoading).toBe(true);

  act(() => void result.current.thread.stop());
  await flushFrames();
  expect(result.current.thread.isLoading).toBe(false);
  unmount();
});

test.each(["polled", "sent", "waiting to join again"])(
  "an accepted stop leaves the next run in another view alone (%s)",
  async (run) => {
    const gateway = mockGateway();
    let accept!: () => void;
    gateway.cancel = () =>
      new Promise((resolve) => {
        accept = () => resolve(new Response(null, { status: 202 }));
      });
    if (run === "polled") gateway.start();
    const { result, unmount } = renderThread();
    await flushFrames();
    if (run === "polled") {
      clientMockState.getHistory.mockResolvedValue([]);
      act(() => gateway.end());
      gateway.status = "running";
      await flushFrames();
    } else await send(result, "Count");
    if (run === "waiting to join again") {
      gateway.failures = Infinity;
      gateway.fail = () => new Response("", { status: 503 });
      act(() => gateway.connection.error(new TypeError("network error")));
      await waitSeconds(1);
    }
    act(() => void result.current.thread.stop());

    // The other view joins the next run, and the tab's pointer names that one.
    window.sessionStorage.clear();
    gateway.failures = 0;
    gateway.start();
    const other = renderThread();
    await flushFrames();
    accept();
    await flushFrames();
    if (run === "waiting to join again") {
      act(() => void result.current.thread.stop());
      await waitSeconds(8);
    }
    expect(clientMockState.cancel.mock.calls).toEqual([["thread-1", "run-1"]]);
    expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe("run-2");
    expect(other.result.current.thread.isLoading).toBe(true);
    unmount();
    other.unmount();
  },
);

// Presses Stop while the run is streamed, then the stream turns into the poll.
async function stopAsStreamEnds(status: number, account?: string) {
  const gateway = mockGateway();
  let answer!: () => void;
  gateway.cancel = () =>
    new Promise((resolve) => {
      answer = () => resolve(new Response(null, { status }));
    });
  gateway.start();
  let endStream!: () => void;
  const notHere = new Error(`HTTP 409: ${JSON.stringify(NOT_ON_THIS_WORKER)}`);
  clientMockState.joinStream.mockImplementation(async function* () {
    throw notHere;
  });
  clientMockState.joinStream.mockImplementationOnce(async function* () {
    yield { event: "values", data: { messages: [] } };
    await new Promise<void>((resolve) => (endStream = resolve));
    throw notHere;
  });
  const view = renderThread(undefined, account);
  await flushFrames();
  act(() => void view.result.current.thread.stop());
  act(() => endStream());
  await flushFrames();
  expect(view.result.current.isStreamActive).toBe(false);
  return { ...view, gateway, answer };
}

function stopWarnings() {
  return toastMockState.error.mock.calls.filter(
    ([text]) => text === enUS.inputBox.stopUnconfirmed,
  );
}

test.each([
  [202, "after the next poll"],
  [502, "after the next poll"],
  [202, "before the next poll"],
  [502, "before the next poll"],
])(
  "a %d for Stop counts when its stream turned into the poll (%s)",
  async (status, when) => {
    // With an account the chat also stays busy while its run is only polled.
    const { result, unmount, answer } = await stopAsStreamEnds(
      status,
      "account-1",
    );
    if (when === "after the next poll") await waitSeconds(3);
    answer();
    await flushFrames();
    expect(stopWarnings()).toHaveLength(status === 502 ? 1 : 0);
    expect(result.current.thread.isLoading).toBe(status === 502);
    act(() => void result.current.thread.stop());
    await flushFrames();
    expect(clientMockState.cancel).toHaveBeenCalledTimes(
      status === 502 ? 2 : 1,
    );
    // One last refresh, then an accepted stop ends the polling.
    await waitSeconds(3);
    const reads = clientMockState.listRuns.mock.calls.length;
    await waitSeconds(10);
    if (status === 202)
      expect(clientMockState.listRuns).toHaveBeenCalledTimes(reads);
    unmount();
  },
);

test.each([202, 502])(
  "a %d for Stop leaves the next message alone when its stream turned into the poll",
  async (status) => {
    const { gateway, result, unmount, answer } = await stopAsStreamEnds(status);
    await waitSeconds(3);
    gateway.saveReply();
    let accept!: () => void;
    gateway.accepted = new Promise((resolve) => (accept = resolve));
    const respond = globalThis.fetch;
    rs.stubGlobal("fetch", (url: string, init: RequestInit) => {
      if (url.endsWith("/runs/stream")) answer();
      return respond(url, init);
    });
    await send(result, "Again");
    accept();
    await waitSeconds(1);
    expect(stopWarnings()).toHaveLength(0);
    expect(shownText(result).slice(-2)).toEqual(["Again", "1"]);
    unmount();
  },
);

test("a refused Stop is silent when its run is found after the next reply", async () => {
  const { gateway, result, unmount, answer } = await stopAsStreamEnds(502);
  let find!: () => void;
  clientMockState.getRun.mockReturnValue(
    new Promise((resolve) => (find = () => resolve(ACTIVE_RUN))),
  );
  answer();
  await flushFrames();
  gateway.saveReply();
  await send(result, "Again");
  act(() => gateway.end());
  await flushFrames();
  expect(result.current.thread.isLoading).toBe(false);
  find();
  await flushFrames();
  expect(stopWarnings()).toHaveLength(0);
  unmount();
});

test("a refused Stop can be tried again while its run is looked up", async () => {
  const { result, unmount, answer } = await stopAsStreamEnds(502, "account-1");
  clientMockState.getRun.mockReturnValue(new Promise(() => undefined));
  answer();
  await flushFrames();
  act(() => void result.current.thread.stop());
  await flushFrames();
  expect(clientMockState.cancel).toHaveBeenCalledTimes(2);
  unmount();
});

test.each(["seen", "only known to the Gateway"])(
  "a refused Stop is silent when the end of its reply was %s",
  async (end) => {
    const gateway = mockGateway();
    gateway.start();
    let refuse!: () => void;
    gateway.cancel = () =>
      new Promise((resolve) => {
        refuse = () => resolve(new Response(null, { status: 502 }));
      });
    const { result, unmount } = renderThread();
    await flushFrames();
    act(() => void result.current.thread.stop());
    if (end === "seen")
      clientMockState.getRun.mockRejectedValue(new Error("connection lost"));
    else clientMockState.getHistory.mockResolvedValue([]);
    act(() => gateway.end());
    await flushFrames();
    refuse();
    await flushFrames();
    expect(stopWarnings()).toHaveLength(0);
    unmount();
  },
);

test.each([
  [202, "sent", "during the next reply"],
  [502, "sent", "during the next reply"],
  [502, "joined", "right after it ended"],
  [502, "sent", "after another chat was opened"],
  [202, "polled", "before the next run has an ID"],
  [502, "polled", "before the next run has an ID"],
  [502, "polled", "after the chat was left"],
])("a %d for Stop on a %s run is ignored %s", async (status, run, when) => {
  const gateway = mockGateway();
  let answer!: (response: Response) => void;
  gateway.cancel = () => new Promise((resolve) => (answer = resolve));
  if (run !== "sent") gateway.start();
  const { result, rerender, unmount } = renderThread();
  await flushFrames();
  if (run === "sent") await send(result, "Count");
  if (when === "after another chat was opened") {
    // While it waits to join again, the SDK goes on with the old chat.
    gateway.failures = Infinity;
    gateway.fail = () => new Response("", { status: 503 });
    act(() => gateway.connection.error(new TypeError("network error")));
  }
  // Without a saved state the run is polled until the runs list shows its end.
  clientMockState.getHistory.mockResolvedValue([]);
  if (run === "polled") act(() => gateway.end());
  await flushFrames();
  expect(result.current.thread.isLoading).toBe(run !== "polled");
  act(() => void result.current.thread.stop());
  await flushFrames();
  if (when === "after the chat was left") unmount();
  else if (when === "after another chat was opened")
    rerender({ threadId: "thread-2" });
  else if (run !== "polled") act(() => gateway.end());
  await flushFrames();
  if (run === "polled") await waitSeconds(3);

  const next = when.includes("next");
  let accept!: () => void;
  if (when === "before the next run has an ID")
    gateway.accepted = new Promise((resolve) => (accept = resolve));
  if (next) await send(result, "Again");
  answer(new Response(null, { status }));
  await flushFrames();
  accept?.();
  await waitSeconds(1);
  expect(clientMockState.cancel).toHaveBeenCalledTimes(1);
  expect(toastMockState.error).not.toHaveBeenCalledWith(
    enUS.inputBox.stopUnconfirmed,
  );
  if (next) {
    expect(result.current.thread.isLoading).toBe(true);
    expect(shownText(result).slice(-2)).toEqual(["Again", "1"]);
    // A question that was cut off would be joined again.
    expect(gateway.requests.at(-1)).toBe("send");
    expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe("run-2");
  }
  unmount();
});

test.each(["sent", "reopened", "opened in a new tab"])(
  "a reply %s does not wait for its last history read forever",
  async (opened) => {
    const gateway = mockGateway();
    if (opened !== "sent") gateway.start();
    if (opened === "reopened") {
      window.sessionStorage.setItem("lg:stream:thread-1", "run-1");
    }
    const { result, unmount } = renderThread();
    await flushFrames();
    if (opened === "sent") await send(result, "Count");
    let answer!: (response: Response) => void;
    gateway.cancel = () => new Promise((resolve) => (answer = resolve));
    act(() => void result.current.thread.stop());
    await flushFrames();

    const limit = new AbortController();
    const timeout = rs.spyOn(AbortSignal, "timeout");
    timeout.mockReturnValue(limit.signal);
    clientMockState.getHistory.mockImplementation(
      (_threadId, options) =>
        new Promise((_resolve, reject) => {
          options?.signal?.addEventListener("abort", () =>
            reject(new DOMException("AbortError", "AbortError")),
          );
        }),
    );
    act(() => gateway.end());
    await flushFrames();
    answer(new Response(null, { status: 202 }));
    await flushFrames();
    expect(result.current.thread.isLoading).toBe(true);

    limit.abort();
    await waitSeconds(3);
    expect(timeout).toHaveBeenLastCalledWith(120_000);
    expect(result.current.thread.isLoading).toBe(false);
    expect(shownText(result)).toEqual(["Count", "1"]);
    expect(toastMockState.error).not.toHaveBeenCalled();
    unmount();
  },
);

// The Gateway writes an event's ID after its data.
test.each(["data: ", "{}]", "\nid: ", "\nid: 2", "\nid: 2-0\n"])(
  "shows an event once when the response ends after %j",
  async (text) => {
    const gateway = mockGateway();
    const { result, unmount } = renderThread();
    await flushFrames();
    await send(result, "Count");
    await act(async () => {
      gateway.cut(text);
      await rs.advanceTimersByTimeAsync(100);
    });
    await waitSeconds(5);
    expect(shownText(result)).toEqual(["Count", "12"]);
    expect(gateway.requests).toEqual(["send", "1-0"]);
    unmount();
  },
);

test.each(["missing", "error"])(
  "keeps the partial reply when only the question was saved (run %s)",
  async (status) => {
    const gateway = mockGateway();
    gateway.failures = Infinity;
    gateway.fail = () => Response.json(NOT_ON_THIS_WORKER, { status: 409 });
    if (status === "missing") {
      gateway.readRun = async () => new Response("", { status: 404 });
    }
    const { result, unmount } = renderThread();
    await flushFrames();
    await send(result, "Count");
    gateway.status = status;
    act(() => gateway.connection.error(new TypeError("network error")));
    await waitSeconds(60);
    expect(shownText(result)).toEqual(["Count", "1"]);
    expect(result.current.thread.isLoading).toBe(false);
    expect(toastMockState.error).toHaveBeenCalledTimes(1);
    unmount();
  },
);

describe.each(["sent", "reopened"])("a %s question", (opened) => {
  const answers = {
    nothing: "",
    "a heartbeat": ": heartbeat\n\n",
    "metadata without an id": 'event: metadata\ndata: {"run_id":"run-1"}\n\n',
    "a custom event": "event: custom\ndata: {}\n\n",
    ...(opened === "sent" && {
      "a cut event": "event: messages\ndata: [{",
    }),
  };
  test.each(
    Object.entries(answers).flatMap(([first, answer]) => [
      { first, then: "rejoins", answer },
      { first, then: "409", answer },
    ]),
  )("goes on when the stream closes after $first ($then)", async (given) => {
    const { then, answer } = given;
    const gateway = mockGateway();
    gateway.firstAnswer = answer;
    const notHere = () => Response.json(NOT_ON_THIS_WORKER, { status: 409 });
    if (then === "409") {
      gateway.failures = Infinity;
      gateway.fail = notHere;
    }
    if (opened === "reopened") {
      gateway.start();
      window.sessionStorage.setItem("lg:stream:thread-1", "run-1");
      gateway.failures += 1;
      gateway.fail = () => {
        gateway.fail = notHere;
        return new Response(gateway.firstAnswer, {
          headers: { "Content-Type": "text/event-stream" },
        });
      };
    }
    const { result, unmount } = renderThread();
    await flushFrames();
    if (opened === "sent") {
      await send(result, "Count");
      act(() => gateway.connection.close());
    }
    await waitSeconds(7);
    expect(result.current.thread.isLoading).toBe(true);
    gateway.saveReply();
    if (then === "rejoins") {
      expect(shownText(result)).toEqual(["Count", "1"]);
      expect(gateway.requests).toEqual([opened === "sent" ? "send" : "-1", ""]);
      // The rest of the reply still arrives when the connection breaks again.
      act(() => gateway.connection.close());
    }
    await waitSeconds(10);
    expect(shownText(result)).toEqual(["Count", "12"]);
    expect(result.current.thread.isLoading).toBe(false);
    expect(toastMockState.error).not.toHaveBeenCalled();
    expect(gateway.requests.slice(1)).not.toContain("send");
    unmount();
  });

  test.each([
    "",
    ": heartbeat\n\n",
    "event: custom\ndata: {}\n\n",
    "event: messages\ndata: [{",
    "409",
  ])("goes on when the first stream after a gap sends %j", async (answer) => {
    const gateway = mockGateway();
    const gap = gapResponse("1-0");
    const lost = answer === "409";
    const answers = [
      lost
        ? Response.json(NOT_ON_THIS_WORKER, { status: 409 })
        : new Response(answer, { headers: gap.headers }),
    ];
    if (opened === "sent") gateway.firstAnswer = await gap.text();
    else {
      gateway.start();
      window.sessionStorage.setItem("lg:stream:thread-1", "run-1");
      answers.unshift(gap);
    }
    gateway.failures = answers.length;
    gateway.fail = () => answers.shift()!;
    const { result, unmount } = renderThread();
    await flushFrames();
    if (opened === "sent") await send(result, "Count");
    await waitSeconds(5);
    expect(gateway.requests.slice(1)).toEqual(lost ? ["1-0"] : ["1-0", "1-0"]);
    expect(shownText(result)).toEqual(lost ? ["Count"] : ["Count", "2"]);
    expect(result.current.thread.isLoading).toBe(true);
    act(() => (lost ? gateway.saveReply() : gateway.end()));
    await waitSeconds(10);
    expect(shownText(result)).toEqual(["Count", "12"]);
    expect(result.current.thread.isLoading).toBe(false);
    expect(toastMockState.error).not.toHaveBeenCalled();
    unmount();
  });

  test.each([401, 404])("stops once when it gets a %d", async (status) => {
    const gateway = mockGateway();
    if (opened === "reopened") {
      gateway.start();
      window.sessionStorage.setItem("lg:stream:thread-1", "run-1");
    }
    const { result, unmount } = renderThread();
    await flushFrames();
    if (opened === "sent") await send(result, "Count");
    const refuse = () => new Response("", { status });
    const { readRun } = gateway;
    gateway.fail = refuse;
    gateway.failures = 1;
    gateway.readRun = async () => {
      gateway.readRun = readRun;
      return refuse();
    };
    gateway.failState = refuse;
    gateway.stateFailures = 1;
    act(() => gateway.connection.error(new TypeError("network error")));
    await waitSeconds(10);
    expect(shownText(result)).toEqual(["Count", "1"]);
    expect(gateway.requests.slice(1)).toEqual(["1-0"]);
    expect(toastMockState.error).toHaveBeenCalledTimes(1);
    expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBeNull();
    unmount();
  });

  test.each([
    ["409", "success", 0],
    ["409", "running", 0],
    ["409", "error", 0],
    ["409", "waiting_for_input", 0],
    ["409", "success", 20],
    ["refused", "success", 0],
    ["refused", "running", 0],
    ["refused", "running", 20],
  ])(
    "shows the saved reply (stream %s, run %s, %d failed reads)",
    async (stream, status, stateFailures) => {
      const gateway = mockGateway();
      if (opened === "reopened") {
        gateway.start();
        window.sessionStorage.setItem("lg:stream:thread-1", "run-1");
      }
      const { result, unmount } = renderThread();
      await flushFrames();
      if (opened === "sent") await send(result, "Count");
      const first = gateway.requests.length;
      expect(first).toBe(1);
      gateway.failures = Infinity;
      if (stream === "409") {
        gateway.fail = () => Response.json(NOT_ON_THIS_WORKER, { status: 409 });
      }
      gateway.stateFailures = stateFailures;
      if (status !== "running") gateway.saveReply();
      gateway.status = status;
      act(() => gateway.connection.error(new TypeError("network error")));
      await waitSeconds(240);
      expect(toastMockState.error.mock.calls).toEqual(
        status === "error" ? [["The model failed"]] : [],
      );
      expect(shownText(result)).toEqual([
        "Count",
        status === "running" ? "1" : "12",
      ]);

      if (status === "running") gateway.saveReply();
      await waitSeconds(stateFailures > 0 ? 240 : 20);
      expect(shownText(result)).toEqual(["Count", "12"]);
      expect(result.current.thread.isLoading).toBe(false);
      expect(new Set(gateway.requests.slice(first))).toEqual(new Set(["1-0"]));
      unmount();
    },
  );

  // One kind of request goes wrong while the rest of the Gateway works.
  test.each([
    "the runs list fails for a minute",
    "the run lookup fails",
    "the run lookup asks to try again",
    "the run lookup and the runs list fail",
    "the state always fails",
    "the state fails after a gap",
    "another worker has the run",
    "another worker has the run after a gap",
    "the stream is empty after a gap",
    "the stream goes on without the part in a gap",
    "the last messages page is empty",
    "the stream does not answer",
    "the stream opens but stays silent",
    "the run lookup does not answer",
    "the state does not answer",
    "the state does not answer after a gap",
    "the run lookup stops halfway",
    "the state stops halfway",
  ])("shows the saved reply when %s", async (problem) => {
    const gateway = mockGateway();
    if (opened === "reopened") {
      gateway.start();
      window.sessionStorage.setItem("lg:stream:thread-1", "run-1");
    }
    const { failState } = gateway;
    const { result, unmount } = renderThread();
    await flushFrames();
    if (opened === "sent") await send(result, "Count");

    const noAnswer = () => new Promise<Response>(() => undefined);
    const halfAnswer = async (signal: AbortSignal) =>
      new Response(
        new ReadableStream({
          start(body) {
            signal.addEventListener("abort", () => body.error(signal.reason));
          },
        }),
        { headers: { "Content-Type": "text/event-stream" } },
      );
    const noStream = (signal?: AbortSignal) => {
      if (problem.endsWith("silent")) return halfAnswer(signal!);
      if (problem.startsWith("the stream goes on")) {
        gateway.saveReply();
        const data = [{ id: "answer-1", type: "ai", content: "!" }, {}];
        return new Response(
          `event: messages\ndata: ${JSON.stringify(data)}\nid: 3-0\n\nevent: end\ndata: null\n\n`,
          { headers: { "Content-Type": "text/event-stream" } },
        );
      }
      if (problem.startsWith("the stream does not")) return noAnswer();
      return problem.startsWith("the stream is empty")
        ? new Response("", { headers: { "Content-Type": "text/event-stream" } })
        : Response.json(NOT_ON_THIS_WORKER, { status: 409 });
    };
    gateway.failures = Infinity;
    gateway.fail = noStream;
    if (problem.endsWith("a gap")) {
      gateway.fail = () => {
        gateway.fail = noStream;
        return gapResponse(problem.includes("goes on") ? "2-0" : null);
      };
    }
    if (problem.includes("runs list")) {
      gateway.listFailures = problem.endsWith("minute") ? 30 : 10;
    }
    if (problem.startsWith("the run lookup")) {
      const { readRun } = gateway;
      gateway.readRun = async () => new Response("", { status: 503 });
      if (problem.endsWith("answer")) gateway.readRun = noAnswer;
      if (problem.endsWith("halfway")) gateway.readRun = halfAnswer;
      if (problem.endsWith("try again")) {
        gateway.readRun = async () => {
          gateway.readRun = readRun;
          return new Response("", { status: 408 });
        };
      }
    }
    if (problem.startsWith("the state")) {
      gateway.stateFailures = problem.includes("always") ? Infinity : 20;
      if (problem.includes("answer")) gateway.failState = noAnswer;
      if (problem.endsWith("halfway")) gateway.failState = halfAnswer;
      if (gateway.failState !== failState) gateway.stateFailures = 1;
    }
    gateway.emptyPages = problem.startsWith("the last") ? Infinity : 0;

    act(() => gateway.connection.error(new TypeError("network error")));
    await waitSeconds(7);
    if (gateway.status === "running") gateway.saveReply();
    await waitSeconds(600);
    expect(shownText(result)).toEqual(["Count", "12"]);
    expect(result.current.thread.isLoading).toBe(false);
    expect(toastMockState.error).not.toHaveBeenCalled();

    // Nothing keeps asking once the reply is complete.
    const reads = clientMockState.listRuns.mock.calls.length;
    const streams = gateway.requests.length;
    await waitSeconds(30);
    expect(clientMockState.listRuns).toHaveBeenCalledTimes(reads);
    expect(gateway.requests).toHaveLength(streams);
    unmount();
  });
});

test.each(["missing", "failed"])(
  "is done with a %s run while the runs list hangs",
  async (ending) => {
    const gateway = mockGateway();
    const { result, unmount } = renderThread();
    await flushFrames();
    await send(result, "Count");
    gateway.failures = Infinity;
    gateway.fail = () => Response.json(NOT_ON_THIS_WORKER, { status: 409 });
    gateway.saveReply();
    if (ending === "missing") {
      gateway.readRun = async () => new Response("", { status: 404 });
    } else {
      gateway.status = "error";
    }
    clientMockState.listRuns.mockReturnValue(new Promise(() => undefined));
    act(() => gateway.connection.error(new TypeError("network error")));
    await waitSeconds(10);
    expect(shownText(result)).toEqual(["Count", "12"]);
    expect(result.current.activeRunId).toBeUndefined();
    unmount();
  },
);
