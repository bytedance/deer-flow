import type { Message, Run } from "@langchain/langgraph-sdk";
import { afterEach, beforeEach, expect, rs, test } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { createElement, type ReactNode, useState } from "react";

import {
  getChatInputStatus,
  getInputSubmitAction,
} from "@/components/workspace/input-box-helpers";
import {
  getAPIClient,
  RunStreamEnded,
  RunStreamUnavailable,
} from "@/core/api/api-client";
import { AuthQueryScopeContext } from "@/core/auth/query-scope";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { notificationBody } from "@/core/notification/body";
import { DEFAULT_LOCAL_SETTINGS } from "@/core/settings/local";
import {
  getToolResultStatus,
  useThreadStream,
  useThreadTokenUsage,
} from "@/core/threads/hooks";
import { changeRunInput } from "@/core/threads/run-inputs";
import { textOfMessage } from "@/core/threads/utils";
import { AttachmentUploadSession } from "@/core/uploads/attachment-upload-session";

// Drives the real SDK useStream (not a mock) so the test pins the SDK
// behavior the hook relies on: one same-tab reconnect from the lg:stream
// pointer, a pointer that survives a failed join, and an onFinish callback
// that runs inside the stream's try.

const clientMockState = rs.hoisted(() => ({
  getHistory: rs.fn(async () => [] as unknown[]),
  useAdapter: false,
  useHttpHistory: false,
  createThread: rs.fn(async (_payload: { signal?: AbortSignal }) => ({
    thread_id: "thread-1",
  })),
  joinStream: rs.fn(),
  stream: rs.fn(),
  cancel: rs.fn(async (_threadId: string, _runId: string) => undefined),
  listRuns: rs.fn(async () => [] as Run[]),
  getRun: rs.fn(async (_threadId: string, _runId: string): Promise<Run> => {
    throw new Error("unavailable");
  }),
}));

const toastMockState = rs.hoisted(() => ({ error: rs.fn() }));

rs.mock("sonner", () => ({
  toast: Object.assign(rs.fn(), {
    error: toastMockState.error,
    warning: rs.fn(),
  }),
}));

rs.mock("@/core/api", () => ({
  getAPIClient: (_mock?: boolean, completed?: ReadonlySet<string>) => {
    const adapter =
      clientMockState.useAdapter && completed
        ? getAPIClient(true, completed).runs
        : undefined;
    const history = clientMockState.useHttpHistory
      ? getAPIClient(true).threads
      : undefined;
    return {
      runs: {
        cancel: clientMockState.cancel,
        stream: adapter?.stream.bind(adapter) ?? clientMockState.stream,
        joinStream:
          adapter?.joinStream.bind(adapter) ?? clientMockState.joinStream,
        list: clientMockState.listRuns,
        get: clientMockState.getRun,
      },
      threads: {
        create: clientMockState.createThread,
        getHistory:
          history?.getHistory.bind(history) ?? clientMockState.getHistory,
        getState:
          history?.getState.bind(history) ?? (async () => ({ values: {} })),
      },
    };
  },
}));

const ACTIVE_RUN = {
  run_id: "run-active",
  status: "running",
} as Run;

function createWrapper(queryClient: QueryClient, account?: string) {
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
        account
          ? createElement(
              AuthQueryScopeContext.Provider,
              { value: account },
              children,
            )
          : children,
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
  account?: string,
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
    { wrapper: createWrapper(queryClient, account) },
  );
  return { queryClient, ...rendered };
}

beforeEach(() => {
  rs.useFakeTimers({
    toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval"],
  });
  window.sessionStorage.clear();
  clientMockState.useAdapter = false;
  clientMockState.useHttpHistory = false;
  clientMockState.listRuns.mockReset();
  clientMockState.getRun.mockReset();
  clientMockState.listRuns.mockResolvedValue([ACTIVE_RUN]);
  clientMockState.joinStream.mockReset();
  clientMockState.stream.mockReset();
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

test.each(["end", "error"])(
  "settles a new chat with a single immediate %s frame",
  async (event) => {
    const original = fetch;
    let total = 100;
    const reads: boolean[] = [];
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = input instanceof Request ? input.url : String(input);
        if (url.includes("/runs/stream")) {
          const data =
            event === "end"
              ? "null"
              : JSON.stringify({ error: "RunError", message: "failed" });
          return new Response(`event: ${event}\ndata: ${data}\n\n`, {
            headers: {
              "Content-Type": "text/event-stream",
              "Content-Location": "/threads/thread-1/runs/first",
            },
          });
        }
        if (url.includes("/token-usage")) {
          reads.push(url.includes("include_active=true"));
          return Response.json({ thread_id: "thread-1", total_tokens: total });
        }
        return original(input, init);
      },
    );
    const runs = getAPIClient(true).runs;
    clientMockState.stream.mockImplementation(runs.stream.bind(runs));
    clientMockState.listRuns.mockResolvedValue([]);
    const client = new QueryClient();
    const { result, unmount } = renderHook(
      () => {
        const [id, setId] = useState<string>();
        const stream = useThreadStream({
          context: DEFAULT_LOCAL_SETTINGS.context,
          threadId: id,
          displayThreadId: "thread-1",
          onStart: (threadId) => setId(threadId),
        });
        return { stream, usage: useThreadTokenUsage(id, stream.tokenUsageRun) };
      },
      { wrapper: createWrapper(client) },
    );
    try {
      await flushFrames();
      await act(async () =>
        result.current.stream.sendMessage("thread-1", {
          text: "first",
          files: [],
        }),
      );
      await flushFrames();
      expect(result.current.stream.tokenUsageRun.settledRunId).toBe("first");
      expect(result.current.usage.data?.total_tokens).toBe(100);
      total = 160;
      await act(async () => {
        await rs.advanceTimersByTimeAsync(3100);
      });
      await flushFrames();
      expect(result.current.usage.data?.total_tokens).toBe(160);
      expect(reads.filter((live) => !live)).toHaveLength(2);
    } finally {
      unmount();
      client.clear();
    }
  },
);

test.each(["offline", "stalled"])(
  "reconciles an ambiguous submission by message ID after a %s list read without resubmitting",
  async (mode) => {
    const original = fetch;
    let id = "";
    let posts = 0;
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = input instanceof Request ? input.url : String(input);
        if (!url.includes("/runs/stream")) return original(input, init);
        posts++;
        if (typeof init?.body !== "string")
          throw new Error("Expected a JSON submission");
        const body = JSON.parse(init.body) as {
          input: { messages: { id: string }[] };
        };
        id = body.input.messages[0]!.id;
        throw new TypeError("connection lost after admission");
      },
    );
    const runs = getAPIClient(true).runs;
    clientMockState.stream.mockImplementation(runs.stream.bind(runs));
    clientMockState.joinStream.mockImplementationOnce(async function* () {
      yield {
        event: "custom",
        data: new RunStreamUnavailable("thread-1", "run-active"),
      };
    });
    clientMockState.listRuns.mockResolvedValue([]);
    const { result, unmount } = renderThread();
    try {
      await flushFrames();
      if (mode === "stalled")
        clientMockState.listRuns.mockReturnValueOnce(
          new Promise<Run[]>(() => undefined),
        );
      else clientMockState.listRuns.mockRejectedValueOnce(new Error("offline"));
      await act(async () =>
        result.current.sendMessage("thread-1", { text: "hello", files: [] }),
      );
      await flushFrames();
      expect(id).toBeTruthy();
      await act(async () => {
        await rs.advanceTimersByTimeAsync(mode === "stalled" ? 46000 : 6100);
      });
      const admitted = {
        ...ACTIVE_RUN,
        kwargs: { input: { messages: [{ id, type: "human" }] } },
      };
      clientMockState.listRuns.mockResolvedValue([admitted]);
      await act(async () => {
        await rs.advanceTimersByTimeAsync(16100);
      });
      await flushFrames();
      expect(result.current.activeRunId).toBe("run-active");
      expect(result.current.tokenUsageRun.active).toBe(true);
      clientMockState.listRuns.mockResolvedValue([
        { ...admitted, status: "success" },
      ]);
      await act(async () => {
        await rs.advanceTimersByTimeAsync(2100);
      });
      await flushFrames();
      expect(result.current.tokenUsageRun.settledRunId).toBe("run-active");
      expect(posts).toBe(1);
    } finally {
      unmount();
    }
  },
);

test("Stop keeps the recovered stream owner when an attachment finishes uploading", async () => {
  let release!: () => void;
  const uploads = new AttachmentUploadSession();
  rs.spyOn(uploads, "uploadAll").mockImplementation(async () => {
    await new Promise<void>((resolve) => {
      release = resolve;
    });
    return [];
  });
  let list!: (value: Run[]) => void;
  clientMockState.listRuns.mockReturnValueOnce(
    new Promise<Run[]>((resolve) => {
      list = resolve;
    }),
  );
  clientMockState.joinStream.mockImplementationOnce(async function* () {
    yield { event: "values", data: { messages: [] } };
    await new Promise<void>(() => undefined);
  });
  const { result, unmount } = renderThread();
  const sent = rs.fn();
  try {
    await flushFrames();
    let submitted!: Promise<unknown>;
    act(() => {
      submitted = result.current
        .sendMessage(
          "thread-1",
          {
            text: "other",
            files: [
              {
                type: "file",
                mediaType: "text/plain",
                url: "data:text/plain,foo",
                filename: "test.txt",
              },
            ],
          },
          undefined,
          { attachmentUploads: uploads, onSent: sent },
        )
        .catch((error: unknown) => error);
    });
    act(() => list([ACTIVE_RUN]));
    await flushFrames();
    expect(result.current.thread.isLoading).toBe(true);
    await act(async () => {
      release();
      await submitted;
    });
    await act(async () => result.current.thread.stop());
    expect(clientMockState.cancel).toHaveBeenCalledWith(
      "thread-1",
      "run-active",
    );
    expect(sent).not.toHaveBeenCalled();
    expect(clientMockState.stream).not.toHaveBeenCalled();
  } finally {
    unmount();
  }
});

test.each([null, "another-run"])(
  "Stop cancels the server run during replay-gap hydration with pointer %s",
  async (pointer) => {
    window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    let signal!: AbortSignal;
    clientMockState.joinStream.mockImplementationOnce(async function* (
      _thread,
      _run,
      options: { signal: AbortSignal },
    ) {
      signal = options.signal;
      // The adapter removes this key before reloading durable state.
      window.sessionStorage.removeItem("lg:stream:thread-1");
      yield { event: "values", data: { messages: [] } };
      await new Promise<void>((resolve) =>
        signal.addEventListener("abort", () => resolve()),
      );
    });
    const { result, unmount } = renderThread();
    try {
      await flushFrames();
      expect(result.current.thread.isLoading).toBe(true);
      expect(clientMockState.cancel).not.toHaveBeenCalled();
      if (pointer) window.sessionStorage.setItem("lg:stream:thread-1", pointer);
      await act(async () => result.current.thread.stop());
      expect(signal.aborted).toBe(true);
      expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
      expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe(pointer);
      expect(clientMockState.cancel).toHaveBeenCalledTimes(1);
      expect(clientMockState.cancel).toHaveBeenCalledWith(
        "thread-1",
        "run-active",
      );
    } finally {
      unmount();
    }
  },
);

test.each(["manual join", "submitted", "SDK reconnect"])(
  "keeps watching a silent %s without opening another stream",
  async (mode) => {
    const original = fetch;
    const reads: boolean[] = [];
    let total = 120;
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = input instanceof Request ? input.url : String(input);
        if (!url.includes("/token-usage")) return original(input, init);
        reads.push(url.includes("include_active=true"));
        return Response.json({ thread_id: "thread-1", total_tokens: total });
      },
    );
    let drop!: () => void;
    if (mode !== "manual join") {
      clientMockState.listRuns.mockResolvedValue([]);
      clientMockState.stream.mockImplementationOnce(async function* (
        _thread,
        _agent,
        options: {
          onRunCreated: (meta: { thread_id: string; run_id: string }) => void;
        },
      ) {
        options.onRunCreated({ thread_id: "thread-1", run_id: "run-active" });
        yield { event: "values", data: { messages: [] } };
        await new Promise<void>((resolve) => {
          drop = resolve;
        });
        throw new Error("lost submitted stream");
      });
    }
    clientMockState.joinStream.mockImplementationOnce(async function* () {
      await new Promise<void>(() => undefined);
      yield { event: "values", data: { messages: [] } };
    });
    const { result, unmount } = renderThread();
    try {
      await flushFrames();
      if (mode !== "manual join") {
        await act(async () =>
          result.current.sendMessage("thread-1", { text: "start", files: [] }),
        );
        await flushFrames();
        expect(result.current.thread.isLoading).toBe(true);
        if (mode === "SDK reconnect") {
          clientMockState.listRuns.mockRejectedValueOnce(new Error("offline"));
          act(() => drop());
          await flushFrames();
          expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
        }
      }
      expect(result.current.thread.isLoading).toBe(true);
      reads.length = 0;
      if (mode === "SDK reconnect") {
        clientMockState.listRuns.mockResolvedValueOnce([]);
        await act(async () => {
          await rs.advanceTimersByTimeAsync(30100);
        });
        await flushFrames();
        expect(result.current.tokenUsageRun.active).toBe(true);
        expect(reads).toContain(true);
      }
      const status =
        mode === "submitted"
          ? "error"
          : mode === "SDK reconnect"
            ? "interrupted"
            : "success";
      clientMockState.listRuns.mockResolvedValue([{ ...ACTIVE_RUN, status }]);
      await act(async () => {
        await rs.advanceTimersByTimeAsync(30100);
      });
      await flushFrames();
      expect(result.current.tokenUsageRun.settledRunId).toBe("run-active");
      expect(result.current.tokenUsageRun.active).toBe(false);
      expect(reads.filter((live) => !live)).toHaveLength(1);
      total = 100;
      await act(async () => {
        await rs.advanceTimersByTimeAsync(3100);
      });
      await flushFrames();
      expect(result.current.usage.data?.total_tokens).toBe(100);
      expect(reads.filter((live) => !live)).toHaveLength(2);
      const count = reads.length;
      const lists = clientMockState.listRuns.mock.calls.length;
      await act(async () => {
        await rs.advanceTimersByTimeAsync(61000);
      });
      expect(reads).toHaveLength(count);
      expect(clientMockState.listRuns.mock.calls).toHaveLength(lists);
      expect(clientMockState.stream).toHaveBeenCalledTimes(
        mode === "manual join" ? 0 : 1,
      );
      expect(clientMockState.joinStream).toHaveBeenCalledTimes(
        mode === "submitted" ? 0 : 1,
      );
    } finally {
      unmount();
    }
  },
);

test.each(["submitted", "native", "newer pointer", "late headers"])(
  "an early status result releases only the completed SDK pointer (%s)",
  async (mode) => {
    const key = "lg:stream:thread-1";
    clientMockState.listRuns.mockResolvedValue([]);
    let admit!: () => void;
    let fail!: () => void;
    const late = new Promise<void>((resolve) => {
      fail = resolve;
    });
    if (mode === "native") {
      window.sessionStorage.setItem(key, "run-active");
      clientMockState.joinStream.mockImplementationOnce(async function* () {
        yield { event: "values", data: { messages: [] } };
        await late;
        yield {
          event: "custom",
          data: new RunStreamEnded("thread-1", "run-active"),
        };
        yield {
          event: "error",
          data: { error: "RunError", message: "late error" },
        };
      });
    } else {
      clientMockState.stream.mockImplementationOnce(async function* (
        _thread,
        _agent,
        options: {
          onRunCreated: (meta: { thread_id: string; run_id: string }) => void;
        },
      ) {
        if (mode === "late headers")
          await new Promise<void>((resolve) => {
            admit = resolve;
          });
        options.onRunCreated({ thread_id: "thread-1", run_id: "run-active" });
        yield { event: "values", data: { messages: [] } };
        await late;
        throw new TypeError("late transport failure");
      });
    }
    const { result, unmount, queryClient } = renderThread();
    try {
      await flushFrames();
      if (mode !== "native") {
        await act(async () =>
          result.current.sendMessage("thread-1", { text: "start", files: [] }),
        );
        await flushFrames();
      }
      if (mode === "late headers") {
        act(() => {
          queryClient.setQueryData(
            ["thread", "thread-1"],
            [{ ...ACTIVE_RUN, status: "error" }],
          );
        });
        await flushFrames();
        act(admit);
        await flushFrames();
      } else expect(window.sessionStorage.getItem(key)).toBe("run-active");
      if (mode === "newer pointer") window.sessionStorage.setItem(key, "next");
      clientMockState.listRuns.mockResolvedValue([
        { ...ACTIVE_RUN, status: "error" },
      ]);
      await act(async () => {
        await rs.advanceTimersByTimeAsync(30100);
      });
      await flushFrames();
      expect(result.current.tokenUsageRun.settledRunId).toBe("run-active");
      if (mode === "newer pointer") {
        expect(window.sessionStorage.getItem(key)).toBe("next");
        return;
      }
      act(fail);
      await flushFrames();
      expect(clientMockState.joinStream).toHaveBeenCalledTimes(
        mode === "native" ? 1 : 0,
      );
      expect(window.sessionStorage.getItem(key)).toBeNull();
      expect(result.current.thread.isLoading).toBe(false);
    } finally {
      unmount();
    }
  },
);

test("Stop releases a pre-header POST before recovery rejoins the previous run", async () => {
  window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
  clientMockState.listRuns.mockResolvedValue([]);
  clientMockState.joinStream
    .mockImplementationOnce(async function* () {
      yield { event: "values", data: { messages: [] } };
      throw new TypeError("native stream lost");
    })
    .mockImplementationOnce(async function* () {
      await new Promise<void>(() => undefined);
      yield { event: "values", data: { messages: [] } };
    });
  clientMockState.stream.mockImplementationOnce(async function* (
    _thread,
    _agent,
    options: { signal: AbortSignal },
  ) {
    await new Promise<void>((_, reject) =>
      options.signal.addEventListener("abort", () =>
        reject(new DOMException("stopped", "AbortError")),
      ),
    );
    yield { event: "values", data: { messages: [] } };
  });
  const { result, unmount } = renderThread();
  try {
    await flushFrames();
    expect(result.current.thread.isLoading).toBe(false);
    await act(async () =>
      result.current.sendMessage("thread-1", { text: "next", files: [] }),
    );
    await flushFrames();
    expect(result.current.thread.isLoading).toBe(true);
    await act(async () => result.current.thread.stop());
    await flushFrames();
    expect(result.current.thread.isLoading).toBe(false);
    expect(clientMockState.cancel).not.toHaveBeenCalled();
    clientMockState.listRuns.mockResolvedValue([ACTIVE_RUN]);
    await act(async () => {
      await rs.advanceTimersByTimeAsync(2200);
    });
    await flushFrames();
    expect(clientMockState.joinStream).toHaveBeenCalledTimes(2);
    expect(result.current.thread.isLoading).toBe(true);
    clientMockState.listRuns.mockResolvedValue([
      { ...ACTIVE_RUN, status: "success" },
    ]);
    await act(async () => {
      await rs.advanceTimersByTimeAsync(31200);
    });
    await flushFrames();
    expect(result.current.tokenUsageRun.settledRunId).toBe("run-active");
    expect(result.current.tokenUsageRun.active).toBe(false);
    expect(clientMockState.joinStream).toHaveBeenCalledTimes(2);
  } finally {
    unmount();
  }
});

test("completed sends release the unmount listener without AbortSignal.any", async () => {
  clientMockState.listRuns.mockResolvedValue([]);
  clientMockState.stream.mockImplementation(async function* () {
    yield { event: "values", data: { messages: [] } };
  });
  const any = Object.getOwnPropertyDescriptor(AbortSignal, "any");
  Reflect.deleteProperty(AbortSignal, "any");
  const { result, unmount } = renderThread();
  try {
    await flushFrames();
    const added = rs.spyOn(AbortSignal.prototype, "addEventListener");
    const removed = rs.spyOn(AbortSignal.prototype, "removeEventListener");
    for (const text of ["one", "two", "three"]) {
      await act(async () =>
        result.current.sendMessage("thread-1", { text, files: [] }),
      );
      await flushFrames();
    }
    expect(clientMockState.stream).toHaveBeenCalledTimes(3);
    // Only the mount signal is reused across all three sends. Ignore
    // one-shot SDK and query signals owned by individual requests.
    for (const signal of new Set(added.mock.contexts)) {
      const subscribed = added.mock.contexts.filter(
        (target) => target === signal,
      );
      if (subscribed.length >= 3)
        expect(
          removed.mock.contexts.filter((target) => target === signal),
        ).toHaveLength(subscribed.length);
    }
  } finally {
    unmount();
    if (any) Object.defineProperty(AbortSignal, "any", any);
  }
});

test("leaving a chat closes only the SDK reader without AbortSignal.any", async () => {
  clientMockState.useAdapter = true;
  clientMockState.listRuns.mockResolvedValue([]);
  const original = fetch;
  let reader: AbortSignal | null | undefined;
  rs.stubGlobal(
    "fetch",
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = input instanceof Request ? input.url : String(input);
      if (!url.endsWith("/runs/stream")) return original(input, init);
      reader = init?.signal;
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(
            new TextEncoder().encode(
              'event: values\ndata: {"messages":[]}\n\n',
            ),
          );
          reader?.addEventListener("abort", () => controller.close(), {
            once: true,
          });
        },
      });
      return new Response(body, {
        headers: {
          "Content-Type": "text/event-stream",
          "Content-Location": "/threads/thread-1/runs/run-active",
        },
      });
    },
  );
  const any = Object.getOwnPropertyDescriptor(AbortSignal, "any");
  Reflect.deleteProperty(AbortSignal, "any");
  try {
    const { result, unmount } = renderThread();
    await flushFrames();
    await act(async () =>
      result.current.sendMessage("thread-1", { text: "start", files: [] }),
    );
    await flushFrames();
    expect(result.current.thread.isLoading).toBe(true);
    expect(reader?.aborted).toBe(false);
    unmount();
    await flushFrames();
    expect(reader?.aborted).toBe(true);
    expect(clientMockState.cancel).not.toHaveBeenCalled();
  } finally {
    if (any) Object.defineProperty(AbortSignal, "any", any);
  }
});

test.each(["terminal", "Stop", "stale preflight"])(
  "recovery does not open another stream after %s",
  async (mode) => {
    const original = fetch;
    const gap = {
      code: "stream_replay_gap",
      run_id: "run-active",
      requested_event_id: null,
      earliest_available_event_id: null,
      latest_available_event_id: null,
      recovery: "reload_durable_state",
    };
    let resume!: () => void;
    let joins = 0;
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = input instanceof Request ? input.url : String(input);
        if (url.includes("/runs/stream"))
          return new Response(
            "event: gap\ndata: " + JSON.stringify(gap) + "\n\n",
            {
              headers: {
                "Content-Type": "text/event-stream",
                "Content-Location": "/threads/thread-1/runs/run-active",
              },
            },
          );
        if (url.endsWith("/runs/run-active")) {
          await new Promise<void>((resolve) => {
            resume = resolve;
          });
          return Response.json({ status: "running" });
        }
        if (url.endsWith("/thread-1/state")) {
          await new Promise<void>((resolve) => {
            resume = resolve;
          });
          return Response.json({ values: { messages: [] } });
        }
        if (url.includes("/run-active/stream")) {
          joins++;
          return new Response("event: end\ndata: null\n\n", {
            headers: { "Content-Type": "text/event-stream" },
          });
        }
        return original(input, init);
      },
    );
    clientMockState.useAdapter = true;
    if (mode === "stale preflight")
      window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    clientMockState.listRuns.mockResolvedValue([]);
    const { result, unmount } = renderThread();
    try {
      await flushFrames();
      if (mode !== "stale preflight") {
        await act(async () =>
          result.current.sendMessage("thread-1", { text: "start", files: [] }),
        );
        await flushFrames();
        expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBeNull();
      }
      expect(resume).toBeDefined();
      if (mode !== "Stop") {
        clientMockState.listRuns.mockResolvedValue([
          { ...ACTIVE_RUN, status: "success" },
        ]);
        await act(async () => {
          await rs.advanceTimersByTimeAsync(30100);
        });
        await flushFrames();
        expect(result.current.tokenUsageRun.settledRunId).toBe("run-active");
      } else {
        await act(async () => result.current.thread.stop());
        expect(clientMockState.cancel).toHaveBeenCalledWith(
          "thread-1",
          "run-active",
        );
      }
      act(resume);
      await flushFrames();
      expect(joins).toBe(0);
      expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBeNull();
      expect(result.current.thread.isLoading).toBe(false);
    } finally {
      unmount();
    }
  },
);

test("reports a declined bootstrap submission without a false finish or automatic retry", async () => {
  clientMockState.listRuns.mockResolvedValue([]);
  clientMockState.stream.mockImplementationOnce(() => {
    throw Object.assign(new Error("not admitted"), { status: 409 });
  });
  const client = new QueryClient();
  const onFinish = rs.fn();
  const onAdmission = rs.fn();
  const { result, unmount } = renderHook(
    () =>
      useThreadStream({
        threadId: "thread-1",
        context: { mode: "flash", is_bootstrap: true },
        onFinish,
      }),
    { wrapper: createWrapper(client) },
  );
  try {
    await flushFrames();
    await act(async () =>
      result.current.sendMessage(
        "thread-1",
        { text: "save", files: [] },
        undefined,
        { onAdmission },
      ),
    );
    await flushFrames();
    expect(onAdmission).toHaveBeenCalledTimes(1);
    expect(onAdmission).toHaveBeenCalledWith(false);
    expect(onFinish).not.toHaveBeenCalled();
    expect(result.current.isResolvingRun).toBe(false);
    expect(clientMockState.stream).toHaveBeenCalledTimes(1);
  } finally {
    unmount();
    client.clear();
  }
});

test.each([
  "EOF",
  "broken body",
  "broken body with receipt",
  "broken body with final",
  "compacted",
  "compacted while refreshing",
  "full status first",
  "full status first messages stalled",
  "full status first messages broken body",
  "full status first messages EOF",
  "full status first late values stalled",
  "compacted advance external",
  "compacted advance rollback external",
  "full status first broken body",
  "full status first stalled",
  "full status first fresh",
  "full status first late values",
  "full gap current",
  "full gap foreign",
  "full gap unmarked",
  "full gap history marker",
  "full gap fresh",
  "full gap rollback",
  "compacted advance",
  "compacted advance no graph",
  "compacted rollback",
  "compacted rollback no graph",
  "compacted advance rollback",
  "compacted advance rollback no graph",
  "compacted interrupted rollback broken body",
  "reattach stale",
  "reattach forward compact",
  "reattach forward compact fresh",
  "reattach forward full",
  "reattach forward compact answer only",
  "reattach forward compact dynamic",
  "full gap reduced",
  "full gap reduced EOF",
  "full gap reduced history EOF",
  "full gap reduced successor EOF",
  "approval gap reduced EOF",
  "full gap reduced advance",
  "full gap reduced advance stamped",
  "full gap reduced advance peer",
  "approval gap reduced advance peer",
  "full gap reduced advance peer EOF",
  "full gap reduced advance first history",
  "approval gap reduced advance first history",
  "full gap reduced advance peer first history",
  "approval gap reduced advance peer first history",
  "full gap reduced rollback peer busy",
  "approval gap reduced rollback peer busy",
  "full gap reduced advance handover active",
  "full gap reduced advance peer handover active",
  "full gap reduced advance handover closed",
  "full gap reduced advance peer handover closed",
  "full gap reduced advance handover distant",
  "full gap reduced advance peer handover distant",
  "full gap reduced advance handover bare",
  "full gap reduced advance peer handover bare",
  "full gap reduced rollback handover running",
  "full gap reduced rollback peer handover running",
  "full gap reduced rollback handover foreign",
  "full gap reduced rollback peer handover foreign",
  "full gap reduced rollback handover earlier",
  "full gap reduced rollback peer handover earlier",
  "full gap reduced rollback handover seq",
  "full gap reduced rollback peer handover seq",
  "approval gap reduced advance handover active",
  "approval gap reduced advance peer handover active",
  "approval gap reduced advance handover closed",
  "approval gap reduced advance peer handover closed",
  "approval gap reduced advance handover distant",
  "approval gap reduced advance peer handover distant",
  "approval gap reduced advance handover bare",
  "approval gap reduced advance peer handover bare",
  "approval gap reduced rollback handover running",
  "approval gap reduced rollback peer handover running",
  "approval gap reduced rollback handover foreign",
  "approval gap reduced rollback peer handover foreign",
  "approval gap reduced rollback handover earlier",
  "approval gap reduced rollback peer handover earlier",
  "approval gap reduced rollback handover seq",
  "approval gap reduced rollback peer handover seq",
  "full gap reduced advance handover distant bare",
  "full gap reduced advance handover empty",
  "full gap reduced advance handover anonymous",
  "full gap reduced advance handover indexed",
  "full gap reduced advance peer handover distant bare",
  "full gap reduced advance peer handover empty",
  "full gap reduced advance peer handover anonymous",
  "full gap reduced advance peer handover indexed",
  "approval gap reduced advance handover distant bare",
  "approval gap reduced advance handover empty",
  "approval gap reduced advance handover anonymous",
  "approval gap reduced advance handover indexed",
  "approval gap reduced advance peer handover distant bare",
  "approval gap reduced advance peer handover empty",
  "approval gap reduced advance peer handover anonymous",
  "approval gap reduced advance peer handover indexed",
  "approval gap reduced advance peer handover legacy",
  "approval gap reduced advance handover legacy",
  "full gap reduced advance handover web",
  "full gap reduced advance handover web active",
  "full gap reduced advance handover renamed",
  "full gap reduced advance handover title late",
  "full gap reduced advance peer handover web",
  "full gap reduced advance peer handover web active",
  "full gap reduced advance peer handover renamed",
  "full gap reduced advance peer handover title late",
  "approval gap reduced advance handover web",
  "approval gap reduced advance handover web active",
  "approval gap reduced advance handover renamed",
  "approval gap reduced advance handover title late",
  "approval gap reduced advance peer handover web",
  "approval gap reduced advance peer handover web active",
  "approval gap reduced advance peer handover renamed",
  "approval gap reduced advance peer handover title late",
  "full gap reduced advance peer handoff",
  "approval gap reduced advance peer handoff",
  "full gap reduced advance peer offline",
  "approval gap reduced advance peer offline",
  "full gap reduced advance peer untagged",
  "approval gap reduced advance peer untagged",
  "full gap reduced rollback peer",
  "approval gap reduced rollback peer",
  "full gap reduced rollback peer mismatch",
  "approval gap reduced rollback peer mismatch",
  "full gap reduced rollback peer missing",
  "full gap reduced advance peer retry",
  "approval gap reduced advance peer retry",
  "full gap reduced rollback peer seq",
  "approval gap reduced rollback peer seq",
  "full gap reduced advance terminal peer",
  "approval gap reduced advance stamped",
  "full gap reduced advance terminal stamped",
  "approval gap reduced advance terminal stamped",
  "approval gap reduced advance",
  "full gap reduced advance terminal",
  "approval gap reduced advance terminal",
  "full gap reduced advance EOF",
  "approval gap reduced advance EOF",
  "full gap reduced advance keep",
  "approval gap reduced advance keep",
  "full gap reduced advance seq",
  "approval gap reduced advance seq",
  "full gap reduced rollback seq",
  "approval gap reduced rollback seq",
  "full gap reduced rollback seq EOF",
  "full gap reduced advance terminal seq",
  "full gap reduced advance terminal keep",
  "full gap reduced advance terminal pending",
  "approval gap reduced advance terminal pending",
  "full gap reduced rollback seq plain",
  "approval gap reduced rollback seq plain",
  "full gap reduced advance terminal seq plain",
  "approval gap reduced advance terminal seq plain",
  "approval gap reduced advance terminal keep",
  "approval gap reduced advance terminal keep EOF",
  "full gap reduced rollback dated keep",
  "approval gap reduced rollback dated keep",
  "full gap reduced rollback seq keep",
  "approval gap reduced rollback seq keep",
  "full gap reduced rollback dated",
  "approval gap reduced rollback dated",
  "full gap reduced rollback dated EOF",
  "full gap reduced advance seq EOF",
  "full gap reduced advance terminal feed",
  "approval gap reduced advance terminal feed",
  "full gap reduced rollback feed",
  "approval gap reduced rollback feed",
  "full gap reduced rollback pending",
  "approval gap reduced rollback pending",
  "full gap reduced rollback invalid seq",
  "full gap reduced no graph",
  "approval gap reduced no graph",
  "full gap reduced no echo",
  "full gap reduced successor",
  "full gap reduced history",
  "full gap reduced history marker",
  "full gap reduced history complete marker",
  "approval gap reduced complete marker",
  "full gap reduced fresh",
  "approval gap reduced",
  "approval gap reduced history",
  "approval gap reduced fresh",
  "reattach fresh",
  "reattach stale with final",
  "full status first late values broken body",
  "full status first EOF",
  "full status first late values EOF",
  "compacted external",
  "compacted disjoint",
  "full while refreshing",
  "compacted broken body",
  "approval",
  "approval compacted",
  "approval stale",
  "approval compacted successor",
  "compacted no graph refreshing",
  "broken body external",
  "broken body external with final",
  "approval foreign",
])("reports the last steered reply after %s", async (mode) => {
  const approval = mode.startsWith("approval");
  const compacted = mode.startsWith("compacted") || mode.startsWith("full");
  const reattach = mode.startsWith("reattach");
  const reduced = mode.includes("gap reduced");
  const advances = mode.includes("reduced advance");
  const peer = mode.includes(" peer");
  const handover = mode.includes(" handover ");
  const recovered =
    peer && advances && !mode.includes("terminal") && !mode.endsWith("retry");
  const keepsSteer = mode.includes(" keep");
  const feedOrder = mode.endsWith("feed");
  const pendingCheckpoint = mode.endsWith("rollback pending");
  const ordered = mode.includes(" seq");
  const plain = mode.endsWith(" plain");
  const versioned =
    peer ||
    advances ||
    mode.includes("rollback dated") ||
    ordered ||
    pendingCheckpoint ||
    feedOrder;
  const terminalOnly = mode.includes("advance terminal");
  const forward = mode.startsWith("reattach forward");
  const gap = mode.startsWith("full gap") || reduced;
  const statusFirst = mode.startsWith("full status first");
  let replays = 0;
  let snapshot: unknown;
  let stateReads = 0;
  const row = () =>
    ({
      ...ACTIVE_RUN,
      thread_id: "thread-1",
      status: stopped ? "success" : "running",
      kwargs: { input: { messages: [prompt] } },
    }) as Run;
  const hold = mode.includes("refreshing") || mode === "compacted broken body";
  const broken = mode.includes("broken body");
  const omitted = !approval && !compacted && !mode.includes("with receipt");
  const run = "run-active";
  const fallback = fetch;
  const items: Parameters<typeof changeRunInput>[1][] = [];
  let reader!: ReadableStreamDefaultController<Uint8Array>;
  let prompt!: Message;
  let posts = 0,
    reads = 0;
  let stopped = false;
  let refreshing: AbortSignal | null | undefined;
  let durable: unknown[] = [];
  let previousReply: unknown;
  let feedPages: {
    data: unknown[];
    has_more: boolean;
    next_before_seq: number | null;
  }[] = [];
  let feedReads = 0;
  const emit = (event: string, data: unknown) =>
    reader.enqueue(
      new TextEncoder().encode(
        "event: " + event + "\ndata: " + JSON.stringify(data) + "\n\n",
      ),
    );
  const notices: string[] = [];
  const titles: string[] = [];
  clientMockState.useAdapter = true;
  clientMockState.useHttpHistory = true;
  clientMockState.listRuns.mockImplementation(async () =>
    !posts
      ? approval
        ? [
            {
              ...ACTIVE_RUN,
              run_id: "paused",
              status: "waiting_for_input",
            } as unknown as Run,
          ]
        : []
      : [
          {
            ...ACTIVE_RUN,
            thread_id: "thread-1",
            status: stopped ? "success" : "running",
          } as Run,
        ],
  );
  // The Gateway projects /history onto a subset of the graph. Unlike
  // /state it does not include applied_run_inputs. Retain the explicit
  // marker cases only as compatibility coverage for richer deployments.
  const historyEntries = () => {
    if (!durable.length) return [];
    reads++;
    if (posts === 1 && reads > 1 && mode.endsWith("first history")) return [];
    // The next run can be admitted before the SDK reads the first
    // history head. Its busy flag belongs to the successor.
    if (handover && posts === 1) {
      if (mode.endsWith("handover empty")) return [];
      const nextPrompt = {
        type: "human",
        id: "next-tab",
        content: "next task",
        additional_kwargs:
          mode.endsWith("anonymous") || mode.includes("handover web")
            ? {}
            : { run_id: "new-run" },
      };
      const ended = mode.endsWith("closed") || mode.endsWith("handover web");
      return [
        {
          checkpoint_id: "next",
          parent_checkpoint_id: mode.includes("distant") ? "middle" : "head",
          created_at: "2026-06-01T00:00:07Z",
          values: {
            title: mode.endsWith("renamed") ? "Another task" : "Project notes",
            messages: [
              ...(mode.endsWith("bare") || mode.includes("handover web")
                ? []
                : durable),
              nextPrompt,
              ...(ended
                ? [
                    {
                      type: "ai",
                      id: "outside",
                      run_id: "new-run",
                      content: "next task result",
                    },
                  ]
                : []),
            ],
          },
          next: ended ? [] : ["model"],
          tasks: ended ? [] : [{ id: "t", name: "model" }],
          metadata: {},
        },
      ];
    }
    const older =
      mode.includes("rollback dated") || mode.includes("invalid seq");
    const marker = mode.endsWith("marker") && durable.at(-1) === previousReply;
    return [
      {
        checkpoint_id: "head",
        parent_checkpoint_id: null,
        created_at: versioned
          ? older
            ? "2026-05-31T23:59:59Z"
            : "2026-06-01T00:00:04Z"
          : null,
        values: {
          messages: durable,
          ...(marker
            ? {
                applied_run_inputs: {
                  run_id: run,
                  ids:
                    reduced && !mode.includes("complete marker")
                      ? [items[0]!.id]
                      : items.map((item) => item.id).sort(),
                },
              }
            : {}),
        },
        next:
          pendingCheckpoint ||
          mode.endsWith("peer busy") ||
          (mode.endsWith("terminal pending") && reads <= 2)
            ? ["model"]
            : [],
        tasks: [],
        metadata: {},
      },
    ];
  };
  rs.stubGlobal(
    "fetch",
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = input instanceof Request ? input.url : String(input);
      if (url.includes("/thread-1/history")) {
        expect(init?.method).toBe("POST");
        return Response.json(historyEntries());
      }
      if (feedPages.length && url.includes("/thread-1/messages/page")) {
        feedReads++;
        return Response.json(feedPages[url.includes("before_seq=12") ? 1 : 0]);
      }
      if (reattach && url.endsWith("/runs/run-active"))
        return Response.json(row());
      if ((gap || reattach) && url.includes("/thread-1/state")) {
        stateReads++;
        // The successful gap read can be the last opportunity to see
        // this state. Later reads can fail or belong to another run.
        if (stateReads > 1 && handover && !mode.endsWith("empty"))
          return Response.json(historyEntries()[0]);
        if (stateReads > 1 && mode.endsWith("offline"))
          return Response.json({}, { status: 503 });
        if (
          stateReads > 1 &&
          (mode.endsWith("handoff") || mode.endsWith("untagged"))
        )
          return Response.json({
            checkpoint_id: "next",
            parent_checkpoint_id: "head",
            values: {
              messages: [
                { type: "human", id: "another", content: "new request" },
              ],
            },
            created_at: "2026-06-01T00:00:06Z",
            next: ["model"],
            tasks: [],
            metadata: {},
          });
        const changed =
          mode.endsWith("mismatch") ||
          (mode.endsWith("peer retry") && stateReads <= 2);
        return Response.json({
          values: snapshot,
          checkpoint_id: changed ? "other" : "head",
          created_at: mode.endsWith("handover earlier")
            ? "2026-05-31T23:58:00Z"
            : "2026-06-01T00:00:04Z",
          next: mode.endsWith("handover running") ? ["model"] : [],
          tasks: [],
          metadata:
            mode.endsWith("untagged") || mode.endsWith("indexed")
              ? { run_message_ids: { final: run } }
              : {},
        });
      }
      if ((gap || reattach) && url.includes("/runs/run-active/stream")) {
        replays++;
        return new Response(
          new ReadableStream<Uint8Array>({
            start(c) {
              reader = c;
            },
          }),
          { headers: { "Content-Type": "text/event-stream" } },
        );
      }
      if (url.endsWith("/runs/stream")) {
        posts++;
        if (typeof init?.body !== "string")
          throw new Error("Expected JSON request");
        const payload = JSON.parse(init.body) as {
          input?: { messages: Message[] };
          command?: unknown;
        };
        if (approval && posts === 1) {
          expect(payload.command).toHaveProperty("resume");
          expect(payload.input ?? null).toBeNull();
        } else prompt = payload.input!.messages[0]!;
        const body = new ReadableStream<Uint8Array>({
          start(c) {
            reader = c;
            if ((reattach || mode.endsWith("stalled")) && posts === 1)
              init?.signal?.addEventListener(
                "abort",
                () => c.error(new DOMException("aborted", "AbortError")),
                { once: true },
              );
          },
        });
        if (posts === 2) {
          durable = [
            prompt,
            {
              type: "ai",
              id: "next",
              content: "next answer",
              run_id: "next-run",
            },
          ];
          emit("end", null);
          reader.close();
        } else if (!approval) emit("values", { messages: [prompt] });
        return new Response(body, {
          headers: {
            "Content-Type": "text/event-stream",
            "Content-Location":
              "/threads/thread-1/runs/" + (posts === 1 ? run : "next-run"),
          },
        });
      }
      if (url.endsWith("/api/features"))
        return Response.json({ run_inputs: true });
      if (url.endsWith("/runs/run-active/inputs")) {
        if (typeof init?.body !== "string")
          throw new Error("Expected JSON request");
        const body = JSON.parse(init.body) as {
          request_id: string;
          text: string;
          mode: "steer";
        };
        const item = {
          id: body.request_id,
          mode: body.mode,
          text: body.text,
          target_run_id: run,
          message_id: "change-" + items.length,
          status: "pending" as const,
          created_at: "2026-06-01T00:00:00Z",
        };
        items.push(item);
        return Response.json(item);
      }
      if (url.endsWith("/threads/thread-1/inputs")) {
        if (hold && items.length === 2) {
          refreshing ??= init?.signal;
          return new Promise<Response>((_, reject) =>
            init?.signal?.addEventListener(
              "abort",
              () => reject(new DOMException("aborted", "AbortError")),
              { once: true },
            ),
          );
        }
        return Response.json({
          active_run_id: posts && !stopped ? run : null,
          items: omitted
            ? []
            : peer || (mode.endsWith("external") && compacted)
              ? items.slice(0, 1)
              : mode === "compacted disjoint" && items.length === 2
                ? stopped
                  ? items.slice(0, 1)
                  : items.slice(1)
                : items,
        });
      }
      return fallback(input, init);
    },
  );
  const mount = (runs?: Run[]) =>
    renderThread(
      (state) => {
        const last = state.messages.at(-1);
        titles.push(state.title);
        notices.push(notificationBody(last ? textOfMessage(last) : null));
      },
      runs,
      "fixture",
    );
  let { result, queryClient, unmount } = mount();
  try {
    await flushFrames();
    if (approval) {
      const request = {
        version: 1 as const,
        kind: "hitl_approval" as const,
        request_id: "approval-1",
        actions: [
          {
            tool_call_id: "tool-1",
            tool_name: "fixture_tool",
            request_id: "approval-1",
            args_summary: "fictional approval",
          },
        ],
        allowed_decisions: ["approve" as const],
        pending_tool_call_ids: ["tool-1"],
      };
      const response = {
        version: 1 as const,
        kind: "human_input_response" as const,
        source: "hitl_approval" as const,
        request_id: "approval-1",
        tool_call_id: "tool-1",
        response_kind: "option" as const,
        option_id: "approve" as const,
        value: "",
      };

      await act(async () => {
        expect(
          await result.current.submitHitlApproval("thread-1", request, [
            response,
          ]),
        ).toBe(true);
      });
    } else
      await act(async () =>
        result.current.sendMessage("thread-1", { text: "start", files: [] }),
      );
    await flushFrames();
    expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe(run);
    const inputCount = plain ? 0 : compacted || reduced || forward ? 2 : 1;
    for (let i = 0; i < inputCount; i++) {
      if (mode.startsWith("broken body external")) {
        items.push({
          id: "external",
          target_run_id: run,
          message_id: "external-message",
          text: "adjust",
          mode: "steer",
          status: "applied",
          created_at: "2026-06-01T00:00:00Z",
        });
        break;
      }
      if (i === 1 && (peer || (mode.endsWith("external") && compacted))) {
        items.push({
          ...items[0]!,
          id: "external",
          message_id: "external-message",
        });
        break;
      }
      expect(result.current.canSendInput).toBe(true);
      await act(async () => {
        const posted = await result.current.sendInput("adjust", "steer");
        expect(posted).toEqual(items[i]);
        items[i]!.status = "applied";
      });
      if (!hold || i === 0)
        await act(async () =>
          queryClient.invalidateQueries({
            queryKey: ["threads", "thread-1", "inputs"],
          }),
        );
      await flushFrames();
    }
    expect(result.current.runInputs.map((i) => i.id)).toEqual(
      omitted
        ? []
        : mode === "compacted disjoint"
          ? [items[1]!.id]
          : items
              .slice(
                0,
                hold || peer || (mode.endsWith("external") && compacted)
                  ? 1
                  : items.length,
              )
              .map((i) => i.id),
    );
    if (hold) expect(refreshing?.aborted).toBe(false);
    const changes = items.map((item) => ({
      type: "human",
      id: item.message_id,
      content: item.text,
      additional_kwargs: { run_id: run, run_input_id: item.id },
    }));
    const previous = {
      type: "ai",
      id: "old",
      ...(ordered
        ? {
            additional_kwargs: {
              deerflow_seq: mode.includes("invalid seq") ? 0 : 10,
            },
          }
        : {}),
      content: "old progress",
      run_id: run,
    };
    const final = {
      type: "ai",
      id: "final",
      ...(ordered || mode.endsWith("stamped")
        ? { additional_kwargs: { deerflow_seq: 12 } }
        : {}),
      content: "final answer",
      run_id: mode === "approval foreign" ? "unrelated" : run,
    };
    const stale = [prompt, ...changes.slice(0, -1), previous];
    const current = [
      approval ? { type: "human", id: "original", content: "start" } : prompt,
      ...changes,
      final,
    ];
    const reducedFinal =
      advances && !keepsSteer ? [final] : [changes.at(-1), final];
    const complete = reduced
      ? current
      : approval
        ? mode === "approval"
          ? [...changes, final]
          : mode === "approval compacted successor"
            ? [
                final,
                { type: "human", id: "another", content: "other" },
                {
                  type: "ai",
                  id: "other",
                  content: "foreign",
                  run_id: "other",
                },
              ]
            : [final]
        : mode.startsWith("compacted")
          ? [changes.at(-1), final]
          : [...stale, changes.at(-1), final];
    previousReply = previous;
    const liveFinal = (compacted && !gap) || mode.includes("with final");
    if (statusFirst) {
      await act(async () => {
        await rs.advanceTimersByTimeAsync(29700);
      });
      await flushFrames();
    }
    const graph = (count: number) =>
      mode.includes("no graph")
        ? {}
        : {
            applied_run_inputs: {
              run_id: run,
              ids: items
                .slice(0, count)
                .map((item) => item.id)
                .sort(),
            },
          };
    if (mode === "full gap rollback" || mode.startsWith("compacted advance")) {
      act(() =>
        emit(
          "values",
          mode === "full gap rollback"
            ? { messages: complete, ...graph(2) }
            : { messages: stale, ...graph(1) },
        ),
      );
      await flushFrames();
      expect(result.current.thread.values.messages.at(-1)?.id).toBe(
        mode === "full gap rollback" ? "final" : "old",
      );
    }
    if (reduced) {
      const observed = advances ? [...current.slice(0, -1), previous] : current;
      act(() => {
        for (const message of mode.endsWith("no echo")
          ? observed.slice(1)
          : observed)
          emit("messages", [message, { langgraph_node: "fixture" }]);
      });
      await act(async () => {
        await rs.advanceTimersByTimeAsync(150);
      });
      await flushFrames();
      expect(result.current.thread.messages.at(-1)?.id).toBe(
        advances ? "old" : "final",
      );
      expect(result.current.thread.messages.map((m) => m.id)).not.toContain(
        advances ? "final" : "old",
      );
      if (mode.includes("successor")) {
        act(() => {
          for (const message of [
            { type: "human", id: "successor", content: "another" },
            {
              type: "ai",
              id: "outside",
              run_id: "elsewhere",
              content: "foreign",
            },
          ])
            emit("messages", [message, { langgraph_node: "fixture" }]);
        });
        await act(async () => {
          await rs.advanceTimersByTimeAsync(150);
        });
        await flushFrames();
        expect(result.current.thread.messages.at(-1)?.id).toBe("outside");
      }
    }
    if (terminalOnly && peer) snapshot = { messages: [final], ...graph(2) };
    if (gap && !terminalOnly) {
      const freshState =
        advances || mode.endsWith("fresh") || mode.includes("reduced history");
      const coversLast =
        !mode.endsWith("rollback peer") &&
        !mode.endsWith("handover foreign") &&
        !mode.endsWith("peer handover earlier") &&
        (freshState || versioned || mode.includes("complete marker"));
      snapshot = reduced
        ? {
            ...(mode.endsWith("title late") ? {} : { title: "Project notes" }),
            messages:
              mode.endsWith("untagged") ||
              mode.endsWith("handover legacy") ||
              mode.endsWith("indexed")
                ? [{ ...final, run_id: undefined }]
                : freshState
                  ? reducedFinal
                  : [previous],
            ...(mode.endsWith("peer missing") ? {} : graph(coversLast ? 2 : 1)),
          }
        : {
            messages: mode === "full gap fresh" ? complete : stale,
            applied_run_inputs:
              mode === "full gap unmarked"
                ? undefined
                : {
                    run_id: mode === "full gap foreign" ? "foreign" : run,
                    ids: items.map((x) => x.id).sort(),
                  },
          };
      act(() => {
        emit("gap", {
          code: "stream_replay_gap",
          run_id: run,
          requested_event_id: "1-0",
          earliest_available_event_id: "2-0",
          latest_available_event_id: "3-0",
          recovery: "reload_durable_state",
        });
        reader.close();
      });
      await flushFrames();
      expect(replays).toBe(1);
      await act(async () => {
        await rs.advanceTimersByTimeAsync(150);
      });
      expect(result.current.thread.messages.at(-1)?.id).toBe(
        freshState ? "final" : "old",
      );
    } else if (!approval && !terminalOnly) {
      act(() =>
        emit("values", {
          messages:
            liveFinal &&
            !mode.includes("late values") &&
            !mode.includes("messages")
              ? complete
              : complete.slice(0, -1),
          applied_run_inputs: mode.includes("no graph")
            ? undefined
            : {
                run_id: run,
                ids: items.map((i) => i.id).sort(),
              },
        }),
      );
      await flushFrames();
      if (mode.includes("rollback")) {
        expect(result.current.thread.values.messages.at(-1)?.id).toBe("final");
        act(() => emit("values", { messages: stale, ...graph(2) }));
        await flushFrames();
        expect(result.current.thread.values.messages.at(-1)?.id).toBe("old");
      }
      if (!mode.includes("no graph"))
        expect(
          result.current.thread.values.applied_run_inputs?.ids,
        ).toHaveLength(items.length);
    }
    if (mode.includes("messages")) {
      act(() => emit("messages", [final, { langgraph_node: "fixture" }]));
      await flushFrames();
    }
    if (reattach) {
      snapshot = forward
        ? { messages: stale, ...graph(1) }
        : {
            messages: liveFinal ? complete : complete.slice(0, -1),
            applied_run_inputs: { run_id: run, ids: items.map((i) => i.id) },
          };
      unmount();
      queryClient.clear();
      await flushFrames();
      clientMockState.listRuns.mockImplementation(async () => [row()]);
      expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe(run);
      ({ result, queryClient, unmount } = mount([row()]));
      await flushFrames();
      expect(replays).toBe(1);
      expect(result.current.thread.values.applied_run_inputs?.ids).toEqual(
        items.slice(0, forward ? 1 : items.length).map((i) => i.id),
      );
      expect(result.current.runInputs).toEqual([]);
      if (mode.includes("stale")) snapshot = { messages: stale };
      if (forward)
        snapshot = {
          messages: mode.includes("compact")
            ? [
                { type: "system", id: "date", content: "context" },
                ...(mode.endsWith("dynamic")
                  ? [{ ...prompt, id: String(prompt.id) + "__user" }]
                  : []),
                ...(mode.endsWith("answer only") ? [final] : reducedFinal),
              ]
            : current,
          ...graph(2),
        };
      act(() => reader.error(new TypeError("before first replay")));
      await flushFrames();
      for (let i = 0; replays < 2 && i < 3; i++) {
        await act(async () => {
          await rs.advanceTimersByTimeAsync(1100);
        });
        await flushFrames();
      }
      expect(replays).toBe(2);
      if (forward) {
        const ids = result.current.thread.values.messages.map((m) => m.id);
        expect(ids.at(-1)).toBe("final");
        expect(
          ids.filter(
            (id) => id === prompt.id || id === String(prompt.id) + "__user",
          ),
        ).toEqual([
          mode.endsWith("dynamic") ? String(prompt.id) + "__user" : prompt.id,
        ]);
      }
      expect(toastMockState.error).toHaveBeenCalled();
      expect(notices).toEqual([]);
    }
    durable =
      mode === "approval stale"
        ? [{ type: "human", id: "paused", content: "earlier" }, previous]
        : approval
          ? complete
          : stale;
    if (reduced)
      durable =
        advances || mode.endsWith("fresh")
          ? reducedFinal
          : keepsSteer
            ? [changes.at(-1), previous]
            : [previous];
    if (forward) durable = mode.endsWith("fresh") ? reducedFinal : stale;
    if (statusFirst) {
      if (mode === "full status first fresh") durable = complete;
      await act(async () => {
        await rs.advanceTimersByTimeAsync(150);
      });
      if (!mode.includes("late values"))
        expect(result.current.thread.values.messages.at(-1)?.id).toBe("final");
    }
    if (feedOrder) {
      // The earlier live delta has no seq yet. The persisted feed can
      // already resolve both IDs, even if a later page repeated a row.
      const entry = (content: typeof final, seq: number) => ({
        run_id: run,
        content,
        seq,
        metadata: { caller: "fixture" },
        created_at: "2026-06-01T00:00:04Z",
      });
      const pages = [
        {
          data: [entry(final, 12), entry(previous, 16)],
          has_more: true,
          next_before_seq: 12,
        },
        { data: [entry(previous, 10)], has_more: false, next_before_seq: null },
      ];
      feedPages = pages;
      queryClient.setQueryData(["thread-messages", "thread-1"], {
        pages,
        pageParams: [null, 12],
      });
    }
    stopped = true;
    if (statusFirst) {
      await act(async () => {
        await rs.advanceTimersByTimeAsync(900);
      });
      await flushFrames();
      expect(result.current.tokenUsageRun.settledRunId).toBe(run);
      expect(result.current.isStreamActive).toBe(true);
      expect(notices).toEqual([]);
      expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBeNull();
      if (mode.includes("late values")) {
        act(() => emit("values", { messages: complete }));
        await flushFrames();
      }
    }
    if (mode.endsWith("stalled")) {
      await act(async () => {
        await rs.advanceTimersByTimeAsync(46000);
      });
    } else
      act(() => {
        if (broken) reader.error(new TypeError("interrupted"));
        else {
          if (!mode.endsWith("EOF") && (compacted || approval || reattach))
            emit("end", null);
          reader.close();
        }
      });
    await flushFrames();
    for (let i = 0; !reads && i < 3; i++)
      await act(async () => {
        await rs.advanceTimersByTimeAsync(2100);
      });
    // After a confirmed status an errored or timed-out reader can deliver
    // its complete live reply directly, without triggering SDK onSuccess.
    if (!statusFirst || (!broken && !mode.endsWith("stalled")))
      expect(reads).toBeGreaterThan(0);
    else expect(notices).toEqual(["final answer"]);
    if (hold) expect(refreshing?.aborted).toBe(true);
    if (broken) expect(toastMockState.error).toHaveBeenCalled();
    if (
      (!reduced || mode.endsWith("marker")) &&
      !liveFinal &&
      !forward &&
      mode !== "full gap rollback"
    )
      durable = complete;
    await act(async () => {
      await rs.advanceTimersByTimeAsync(
        mode.endsWith("offline") ? 65000 : 8500,
      );
    });
    await flushFrames();
    expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBeNull();
    await act(async () =>
      result.current.sendMessage("thread-1", { text: "again", files: [] }),
    );
    await flushFrames();
    expect(posts).toBe(2);
    if (feedOrder) expect(feedReads).toBeGreaterThan(0);
    expect(notices).toEqual([
      mode === "approval foreign" ? notificationBody(null) : "final answer",
      "next answer",
    ]);
    if (handover && advances) expect(titles[0]).toBe("Project notes");
    if (peer) {
      if (handover || ordered || recovered || mode.endsWith("peer busy"))
        expect(stateReads).toBe(1);
      else if (mode.endsWith("peer retry")) expect(stateReads).toBe(3);
      else expect(stateReads).toBeGreaterThan(terminalOnly ? 0 : 1);
    }
  } finally {
    unmount();
    queryClient.clear();
  }
});

function steerReceipt(runId: string, hidden = false) {
  return {
    type: "human",
    id: "steer",
    content: "adjust the response",
    additional_kwargs: {
      run_id: runId,
      run_input_id: "input",
      run_input_source: hidden ? "extension" : "user",
      hide_from_ui: hidden,
    },
  };
}

function injectedContext(id: string, memory: boolean) {
  const additional_kwargs = {
    hide_from_ui: true,
    dynamic_context_reminder: true,
  };
  return [
    { type: "system", id, content: "date reminder", additional_kwargs },
    ...(memory
      ? [
          {
            type: "human",
            id: id + "__memory",
            content: "private context",
            additional_kwargs,
          },
        ]
      : []),
  ];
}

test.each([
  "dynamic",
  "dynamic memory",
  "reference",
  "reference dynamic",
  "reference stamped",
  "native dynamic",
  "post stale delta",
  "live steer lag",
  "live progress",
  "live progress then steer",
  "live progress then pending",
  "only prompt",
  "tool lag",
  "tool only",
  "early call",
  "post stale",
  "post late receipt",
  "post stream applying",
  "post stream marker",
  "post stream marker alone",
  "post late poll",
  "post delayed applied",
  "post delayed cancelled",
  "post delayed EOF",
  "post delayed EOF cancelled",
  "post delayed unknown",
  "post stream omitted",
  "post stream foreign",
  "post stream foreign late",
  "post double stream",
  "post compacted answer",
  "post compacted foreign",
  "post double full",
  "post double trimmed",
  "post double latest",
  "post double stale",
  "post double late",
  "post double cap",
  "post double cap full",
  "post double cap restored",
  "post double cap empty",
  "post double cap older stream",
  "post tool",
  "post stale live",
  "post unapplied",
  "post applied missing",
  "compacted answer",
  "native compacted answer",
  "compacted foreign",
  "compacted successor",
  "steer",
  "queue",
  "native steer",
  "hidden steer",
  "initial steer",
  "foreign input",
  "steer pending",
  "steer after progress",
  "steer no answer",
  "top level steer",
  "prior",
  "held",
  "early EOF",
  "successor",
  "joined",
  "native",
  "native successor",
  "native delayed",
  "fast",
  "offline",
  "lost",
])("delivers the admitted chat turn once with %s history", async (mode) => {
  const posting =
    mode === "steer" || mode === "queue" || mode.startsWith("post ");
  const dynamic = mode.includes("dynamic");
  const reference = mode.startsWith("reference");
  const received: Record<string, unknown>[] = [];
  const double = mode.startsWith("post double");
  const capped = mode.startsWith("post double cap");
  const unresolved = capped
    ? Array.from(
        {
          length:
            mode === "post double cap full"
              ? 30
              : mode === "post double cap empty"
                ? 32
                : 31,
        },
        (_, i) => ({
          id: "pending-" + i,
          message_id: "old-" + i,
          target_run_id: "old-" + Math.floor(i / 16),
          text: "prior",
          mode: "queue",
          status: "not_applied",
          created_at: "2026-11-26T00:00:00Z",
        }),
      )
    : [];
  const streamInput = mode.startsWith("post stream");
  const delayed = mode.startsWith("post delayed ");
  let cancelled = false;
  const late =
    mode.startsWith("post late ") || mode === "post double cap restored";
  const omitted =
    mode === "post stream omitted" || mode === "post stream marker alone";
  let releaseHistory!: () => void;
  const historyGate = new Promise<void>((resolve) => {
    releaseHistory = resolve;
  });
  let historyPending = false;
  let updated = false;
  const receiptStatus = () =>
    mode === "post unapplied" || mode === "post stream foreign"
      ? "not_applied"
      : ((late && !capped) || delayed) && !updated
        ? "pending"
        : cancelled
          ? "cancelled"
          : streamInput
            ? "applying"
            : "applied";
  let earlier: ReturnType<typeof steerReceipt> | undefined;
  const joined = mode === "joined" || mode.startsWith("native");
  if (mode.startsWith("native"))
    window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
  const concurrent = mode === "held" || mode === "early EOF";
  let release!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  let id = joined ? "remote" : "";
  let followUp = "";
  let ended = false;
  let applied = steerReceipt("run-active", mode === "hidden steer");
  if (posting) {
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = input instanceof Request ? input.url : String(input);
        if (url.endsWith("/api/features"))
          return Response.json({ run_inputs: true });
        if (
          init?.method === "DELETE" &&
          url.endsWith("/inputs/" + applied.additional_kwargs.run_input_id)
        ) {
          cancelled = true;
          return Response.json({ status: "cancelled" });
        }
        if (url.endsWith("/threads/thread-1/inputs")) {
          return Response.json({
            active_run_id: id && !ended ? "run-active" : null,
            items: omitted
              ? []
              : [
                  ...unresolved,
                  ...received
                    .slice(
                      Math.max(0, received.length + unresolved.length - 32),
                    )
                    .map((item) => ({
                      ...item,
                      status: receiptStatus(),
                    })),
                ],
          });
        }
        if (
          url.endsWith("/runs/run-active/inputs") &&
          init?.method === "POST"
        ) {
          if (typeof init.body !== "string")
            throw new Error("Expected JSON input");
          const body = JSON.parse(init.body) as {
            request_id: string;
            text: string;
            mode: string;
          };
          const receipt = {
            id: body.request_id,
            message_id: received.length === 0 ? "applied" : "second",
            target_run_id: "run-active",
            mode: body.mode,
            text: body.text,
            status: "pending",
            created_at: "2026-11-27T00:00:00Z",
          };
          received.push(receipt);
          return Response.json(receipt);
        }
        return Response.json({
          data: [],
          has_more: false,
          next_before_seq: null,
        });
      },
    );
  }
  let reads = 0;
  const row = () =>
    ({
      ...ACTIVE_RUN,
      thread_id: "thread-1",
      status: ended ? "success" : "running",
      kwargs: { input: { messages: [{ type: "human", id }] } },
    }) as Run;
  clientMockState.listRuns.mockImplementation(async () =>
    concurrent && ended
      ? [
          {
            ...ACTIVE_RUN,
            run_id: "next",
            thread_id: "thread-1",
            kwargs: { input: { messages: [{ type: "human", id: "next" }] } },
          } as Run,
          row(),
        ]
      : (joined && mode !== "native delayed") || ended
        ? [row()]
        : [],
  );
  clientMockState.joinStream.mockImplementation(async function* () {
    if (concurrent) {
      followUp = "next";
      yield { event: "custom", data: new RunStreamEnded("thread-1", "next") };
      return;
    }
    yield {
      event: "custom",
      data: mode.startsWith("native ")
        ? new RunStreamEnded("thread-1", "run-active")
        : new RunStreamUnavailable("thread-1", "run-active"),
    };
  });
  if (!joined)
    clientMockState.stream.mockImplementationOnce(
      async function* (_thread, _assistant, options) {
        id = options.input.messages[0].id;
        if (mode === "lost") throw new TypeError("headers lost");
        options.onRunCreated({ thread_id: "thread-1", run_id: "run-active" });
        if (reference)
          expect(options.context.conversation_references).toEqual([
            "thread-reference",
          ]);
        if (posting) await held;
        if (capped)
          yield {
            event: "values",
            data: {
              messages: [
                { type: "human", id, content: "ask" },
                earlier,
                ...(mode === "post double cap older stream" ||
                mode === "post double cap restored"
                  ? []
                  : [applied]),
              ],
            },
          };
        if (streamInput || mode === "post double stream")
          yield {
            event: "values",
            data: {
              messages: [
                { type: "human", id, content: "ask" },
                {
                  type: "ai",
                  id: "early",
                  content: "working",
                  run_id: "run-active",
                },
                ...(mode.startsWith("post stream marker") ||
                mode.startsWith("post stream foreign")
                  ? []
                  : [applied]),
                ...(mode === "post double stream"
                  ? [
                      {
                        type: "ai",
                        id: "last",
                        run_id: "run-active",
                        content: "answer",
                      },
                    ]
                  : []),
              ],
              ...(mode === "post stream applying" ||
              mode === "post stream omitted"
                ? {}
                : {
                    applied_run_inputs: {
                      run_id: mode.startsWith("post stream foreign")
                        ? "foreign"
                        : "run-active",
                      ids: [
                        ...(earlier
                          ? [earlier.additional_kwargs.run_input_id]
                          : []),
                        applied.additional_kwargs.run_input_id,
                      ],
                    },
                  }),
            },
          };
        if (mode.startsWith("live progress"))
          yield {
            event: "values",
            data: {
              messages: [
                { type: "human", id, content: "ask" },
                { type: "ai", id: "early", content: "working" },
              ],
            },
          };
        if (mode === "post stale live" || mode === "live steer lag")
          yield {
            event: "values",
            data: {
              messages: [
                { type: "human", id, content: "ask" },
                { type: "ai", id: "early", content: "working" },
                applied,
                { type: "ai", id: "final", content: "answer" },
              ],
            },
          };
        if (mode === "post stale delta") {
          for (const msg of [
            { type: "ai", id: "early", content: "working" },
            applied,
            { type: "ai", id: "final", content: "answer" },
          ])
            yield { event: "messages", data: [msg, {}] };
        }
        if (mode === "offline") throw new TypeError("connection lost");
        yield {
          event: "custom",
          data:
            mode === "early EOF" || (delayed && mode.includes("EOF"))
              ? new RunStreamUnavailable("thread-1", "run-active")
              : new RunStreamEnded("thread-1", "run-active"),
        };
      },
    );
  clientMockState.getHistory.mockImplementation(async () => {
    if (!id) return [];
    if (mode === "held") await held;
    const prior = [
      { type: "human", id: "old", content: "ask" },
      { type: "ai", content: "old" },
    ];
    const first = reads === 0;
    if (late && first) {
      historyPending = true;
      await historyGate;
    }
    const omitInput =
      (delayed && (!updated || cancelled)) ||
      mode === "post stale live" ||
      mode === "live steer lag" ||
      mode === "post unapplied" ||
      mode === "post stream foreign" ||
      mode === "post applied missing" ||
      (first && (mode.startsWith("post stale") || late || streamInput));
    const tool =
      mode === "tool only" ||
      (first && ["tool lag", "post tool", "early call"].includes(mode));
    const incomplete =
      omitInput ||
      tool ||
      mode === "only prompt" ||
      mode === "live progress then pending";
    if (
      mode.startsWith("post ") ||
      tool ||
      mode === "tool lag" ||
      mode === "early call"
    )
      reads++;
    const current = [
      ...(dynamic ? injectedContext(id, mode === "dynamic memory") : []),
      { type: "human", id: dynamic ? id + "__user" : id, content: "ask" },
      ...(reference
        ? [
            {
              type: "human",
              id: "ref",
              content:
                'Read-only conversation references for this run: ["thread-reference"]',
              additional_kwargs: {
                hide_from_ui: true,
                ...(mode === "reference stamped"
                  ? { run_id: "run-active" }
                  : {}),
              },
            },
          ]
        : []),
      ...(mode === "live progress" || mode === "live progress then pending"
        ? [
            { type: "ai", id: "early", content: "working" },
            ...(mode === "live progress then pending" ? [applied] : []),
          ]
        : []),
      ...(mode.startsWith("post ") || mode === "live steer lag"
        ? [
            { type: "ai", id: "early", content: "working" },
            ...(omitInput ? [] : [applied]),
          ]
        : []),
      ...(tool
        ? [
            {
              type: "ai",
              id: "call",
              content: "working",
              tool_calls: [{ id: "t", name: "search", args: {} }],
            },
            ...(mode === "early call"
              ? []
              : [
                  {
                    type: "tool",
                    name: "search",
                    tool_call_id: "t",
                    content: "intermediate",
                  },
                ]),
          ]
        : []),
      ...(mode.endsWith("steer") || mode === "queue"
        ? [
            ...(mode === "initial steer"
              ? []
              : [{ type: "ai", id: "early", content: "working" }]),
            mode === "queue"
              ? { ...applied, additional_kwargs: { run_id: "next" } }
              : mode === "top level steer"
                ? {
                    ...applied,
                    run_id: "run-active",
                    additional_kwargs: { run_input_id: "input" },
                  }
                : applied,
          ]
        : []),
      ...(mode === "steer after progress" || mode === "steer no answer"
        ? [{ type: "ai", content: "not final" }]
        : []),
      ...(mode === "steer no answer" ||
      ((mode === "steer pending" || mode === "steer after progress") &&
        !reads++)
        ? [steerReceipt("run-active")]
        : incomplete
          ? []
          : [{ type: "ai", id: "final", content: "answer" }]),
      ...(mode === "foreign input"
        ? [steerReceipt("next"), { type: "ai", content: "other" }]
        : []),
    ];
    const next = [
      { type: "human", id: followUp || "next", content: "ask" },
      { type: "ai", content: "other" },
    ];
    const stale =
      mode === "post double stale" ||
      ((mode === "post double late" || capped) && first);
    const messages = double
      ? [
          ...(mode === "post double latest"
            ? []
            : [{ type: "human", id, content: "ask" }]),
          ...(earlier &&
          mode !== "post double trimmed" &&
          mode !== "post double latest" &&
          mode !== "post double stream"
            ? [earlier]
            : []),
          ...(stale ? [] : [applied]),
          {
            type: "ai",
            id: stale ? "early" : "last",
            run_id: "run-active",
            content: stale ? "working" : "answer",
          },
          ...next,
        ]
      : mode.includes("compacted")
        ? [
            {
              type: "ai",
              id: "tail",
              run_id: mode.endsWith("compacted foreign")
                ? "other"
                : "run-active",
              content: "answer",
            },
            ...next,
            ...(mode === "compacted successor"
              ? [
                  {
                    type: "ai",
                    id: "later",
                    run_id: "run-active",
                    content: "other",
                  },
                ]
              : []),
          ]
        : (mode === "prior" && !reads++) || (mode === "fast" && !followUp)
          ? prior
          : [
              ...prior,
              ...current,
              ...(mode === "successor" ||
              mode.endsWith("steer") ||
              mode === "queue" ||
              mode.startsWith("native ") ||
              followUp
                ? next
                : []),
            ];
    return [
      {
        values: { messages },
        next: [],
        tasks: [],
        metadata: {},
        created_at: "2026-11-27T00:00:00Z",
        checkpoint: {
          thread_id: "thread-1",
          checkpoint_ns: "",
          checkpoint_id: "c",
        },
        parent_checkpoint: null,
      },
    ];
  });
  const finish = rs.fn();
  const { result, unmount, queryClient } = renderThread(
    finish,
    undefined,
    posting ? "fixture" : undefined,
  );
  try {
    await flushFrames();
    if (!joined)
      await act(async () =>
        result.current.sendMessage(
          "thread-1",
          { text: "ask", files: [] },
          undefined,
          reference
            ? { conversationReferences: ["thread-reference"] }
            : undefined,
        ),
      );
    await flushFrames();
    if (posting) {
      await act(async () => {
        await queryClient.invalidateQueries({
          queryKey: ["threads", "thread-1", "inputs"],
        });
      });
      await flushFrames();
      for (let index = 0; index < (double ? 2 : 1); index++) {
        await act(async () => {
          const inputMode = mode === "queue" ? "queue" : "steer";
          const item = await result.current.sendInput(
            "adjust the response",
            inputMode,
          );
          expect(item).toMatchObject({
            target_run_id: "run-active",
            mode: inputMode,
            message_id: index === 0 ? "applied" : "second",
            text: "adjust the response",
          });
          if (index === 1) earlier = applied;
          applied = {
            ...applied,
            id: item.message_id,
            content: item.text,
            additional_kwargs: {
              ...applied.additional_kwargs,
              run_input_id: item.id,
            },
          };
          if (mode.endsWith("cancelled"))
            await changeRunInput("thread-1", item, "cancel");
        });
        await flushFrames();
        const state = queryClient.getQueryData<{ items: { status: string }[] }>(
          ["threads", "thread-1", "inputs", "fixture"],
        );
        if (omitted) expect(state?.items).toHaveLength(0);
        else {
          expect(state?.items).toHaveLength(
            Math.min(unresolved.length + index + 1, 32),
          );
          if (unresolved.length < 32)
            expect(state?.items.at(-1)).toMatchObject({
              status: receiptStatus(),
              id: applied.additional_kwargs.run_input_id,
            });
          if (earlier && unresolved.length === 31)
            expect(state?.items.at(-2)?.status).toBe("not_applied");
        }
      }
      if (earlier)
        expect(earlier.additional_kwargs.run_input_id).not.toBe(
          applied.additional_kwargs.run_input_id,
        );
      release();
      await flushFrames();
      if (late) {
        expect(historyPending).toBe(true);
        updated = true;
        if (capped) unresolved.pop();
        await act(async () => {
          if (mode === "post late poll") {
            await rs.advanceTimersByTimeAsync(5100);
            return;
          }
          await queryClient.invalidateQueries({
            queryKey: ["threads", "thread-1", "inputs"],
          });
        });
        const state = queryClient.getQueryData<{ items: { status: string }[] }>(
          ["threads", "thread-1", "inputs", "fixture"],
        );
        if (capped)
          expect(state?.items.slice(-2).map((item) => item.status)).toEqual([
            "applied",
            "applied",
          ]);
        else expect(state?.items[0]?.status).toBe("applied");
        releaseHistory();
        await flushFrames();
      }
    }
    ended = true;
    await act(async () => {
      await queryClient.invalidateQueries({
        queryKey: ["thread", "thread-1"],
      });
    });
    await flushFrames();
    if (concurrent) {
      release();
      await flushFrames();
      expect(
        clientMockState.joinStream.mock.calls.map((call) => call[1]),
      ).toEqual(["next"]);
    }
    if (delayed) {
      expect(reads).toBeGreaterThan(0);
      if (mode !== "post delayed unknown") updated = true;
      await act(async () => {
        await rs.advanceTimersByTimeAsync(5500);
      });
      await flushFrames();
      if (updated)
        expect(result.current.runInputs[0]?.status).toBe(
          mode.endsWith("cancelled") ? "cancelled" : "applied",
        );
    }
    const sendAgain = async () => {
      clientMockState.stream.mockImplementationOnce(
        async function* (_thread, _assistant, options) {
          followUp = options.input.messages[0].id;
          options.onRunCreated({ thread_id: "thread-1", run_id: "next" });
          yield {
            event: "custom",
            data: new RunStreamEnded("thread-1", "next"),
          };
        },
      );
      await act(async () =>
        result.current.sendMessage("thread-1", { text: "again", files: [] }),
      );
      await flushFrames();
    };
    if (mode === "fast") {
      await act(async () => {
        await rs.advanceTimersByTimeAsync(250);
      });
      expect(finish).not.toHaveBeenCalled();
      await sendAgain();
    }
    await act(async () => {
      await rs.advanceTimersByTimeAsync(3200);
    });
    await flushFrames();
    expect(finish).toHaveBeenCalledTimes(mode === "fast" || concurrent ? 2 : 1);
    if (mode === "fast" || concurrent)
      expect(finish.mock.calls[1]?.[0].messages.at(-1)?.content).toBe("other");
    const last = (
      finish.mock.calls[0]?.[0] as { messages: Message[] }
    ).messages.at(-1);
    const expected = [
      "compacted foreign",
      "post compacted foreign",
      "post double stale",
      "steer no answer",
      "only prompt",
      "tool only",
      "post applied missing",
      "post delayed unknown",
      "live progress then pending",
    ].includes(mode)
      ? undefined
      : mode.endsWith("cancelled") ||
          mode === "queue" ||
          mode === "post unapplied" ||
          mode === "post stream foreign"
        ? "working"
        : "answer";
    expect(last?.content).toBe(expected);
    expect(notificationBody(last ? textOfMessage(last) : null)).toBe(
      expected ?? "Conversation finished",
    );
    expect(clientMockState.stream).toHaveBeenCalledTimes(
      joined ? 0 : mode === "fast" ? 2 : 1,
    );
    if (
      mode.startsWith("post ") ||
      dynamic ||
      reference ||
      mode === "tool lag"
    ) {
      expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBeNull();
      await sendAgain();
      expect(clientMockState.stream).toHaveBeenCalledTimes(joined ? 1 : 2);
      expect(finish).toHaveBeenCalledTimes(2);
      expect(finish.mock.calls[1]?.[0].messages.at(-1)?.content).toBe("other");
    }
  } finally {
    releaseHistory();
    release();
    unmount();
    queryClient.clear();
  }
});

test.each([
  "end",
  "early EOF",
  "overlap",
  "paused head",
  "lagging REST",
  "single answer",
  "next turn",
  "external turn",
  "older than pause",
  "compacted",
  "unrelated head",
  "repeated unrelated head",
  "late attribution",
  "foreign run",
  "boundary fallback",
  "pause tool call",
  "next approval",
  "steered approval EOF",
  "inherited waiting",
  "only older turns",
  "different older progress",
  "older progress",
  "inherited extension EOF",
  "answered pause extension EOF",
  "pause extension EOF",
  "unlisted delay",
  "older listing EOF",
  "second pause EOF",
  "later lookup EOF",
  "permanently old",
  "delayed reuse",
  "successor reuse EOF",
  "partial rollback EOF",
  "tool rollback EOF",
  "previously reused EOF",
  "older visible EOF",
  "detail pause EOF",
  "indexed lookup EOF",
  "inherited successor EOF",
  "two approvals EOF",
  "reused tool EOF",
  "partial index EOF",
  "compacted handoff EOF",
  "compacted marker EOF",
  "approved tool fallback EOF",
  "unrelated tool fallback EOF",
  "unowned end",
  "tagged after end",
  "unowned EOF",
  "tagged after EOF",
  "stream values before EOF",
])(
  "delivers the approved continuation once after %s without a new human message",
  async (ending) => {
    clientMockState.listRuns.mockResolvedValue(
      ending === "unlisted delay"
        ? []
        : [
            {
              ...ACTIVE_RUN,
              run_id: ["second pause EOF", "older listing EOF"].includes(ending)
                ? "other-pause"
                : "paused",
              status: "waiting_for_input",
            } as unknown as Run,
          ],
    );
    const request = {
      version: 1 as const,
      kind: "hitl_approval" as const,
      request_id: "approval-1",
      actions: [
        {
          tool_call_id: "tool-1",
          tool_name: "fixture_tool",
          request_id: "approval-1",
          args_summary: "fictional approval",
        },
      ],
      allowed_decisions: ["approve" as const],
      pending_tool_call_ids: ["tool-1"],
    };
    const response = {
      version: 1 as const,
      kind: "human_input_response" as const,
      source: "hitl_approval" as const,
      request_id: "approval-1",
      tool_call_id: "tool-1",
      response_kind: "option" as const,
      option_id: "approve" as const,
      value: "",
    };
    const disconnected = ending.endsWith("EOF") || ending === "lagging REST";
    const unreadable = [
      "unowned end",
      "tagged after end",
      "unowned EOF",
      "tagged after EOF",
      "stream values before EOF",
    ].includes(ending);
    const answer = {
      type: "ai",
      id: "resume-answer",
      content: "Approved continuation finished",
      ...(ending === "next approval"
        ? {
            run_id: "resumed",
            tool_calls: [{ id: "tool-2", name: "fixture_tool", args: {} }],
          }
        : {}),
      ...([
        "late attribution",
        "unrelated head",
        "end",
        "early EOF",
        "tagged after end",
        "tagged after EOF",
      ].includes(ending)
        ? { run_id: "resumed" }
        : {}),
      ...(ending === "boundary fallback" ? { run_id: "paused" } : {}),
    };
    let readingExtension = false;
    let humanId = "old";
    let release!: () => void;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    if (ending === "overlap") {
      clientMockState.listRuns.mockResolvedValue([]);
      clientMockState.stream.mockImplementationOnce(
        async function* (_thread, _assistant, options) {
          humanId = options.input.messages[0].id;
          options.onRunCreated({ thread_id: "thread-1", run_id: "paused" });
          yield {
            event: "custom",
            data: new RunStreamEnded("thread-1", "paused"),
          };
        },
      );
    }
    clientMockState.stream.mockImplementationOnce(async function* (
      _thread: string,
      _assistant: string,
      options: {
        input?: unknown;
        command?: unknown;
        onRunCreated: (meta: { thread_id: string; run_id: string }) => void;
      },
    ) {
      expect(options.input ?? null).toBeNull();
      expect(options.command).toEqual({ resume: { responses: [response] } });
      options.onRunCreated({ thread_id: "thread-1", run_id: "resumed" });
      if (ending === "inherited waiting") {
        const pending = {
          ...ACTIVE_RUN,
          thread_id: "thread-1",
          run_id: "resumed",
          status: "waiting_for_input",
        } as unknown as Run;
        clientMockState.listRuns.mockResolvedValue([pending]);
        clientMockState.getRun.mockResolvedValue(pending);
      }
      if (ending === "stream values before EOF")
        yield {
          event: "values",
          data: {
            messages: [
              { type: "human", id: "paused", content: "paused" },
              {
                type: "tool",
                id: "approved",
                tool_call_id: "tool-1",
                content: "ok",
              },
              answer,
            ],
          },
        };
      yield {
        event: "custom",
        data: !disconnected
          ? new RunStreamEnded("thread-1", "resumed")
          : new RunStreamUnavailable("thread-1", "resumed"),
      };
    });
    const paused = [
      {
        type: "human",
        id: humanId,
        content: "paused",
        additional_kwargs: { run_id: "paused" },
      },
      { type: "ai", id: "previous", content: "earlier answer" },
      { type: "ai", id: "explanation", content: "approval needed" },
    ];
    const checkpoint = (messages: unknown[]) => [
      { values: { messages }, next: [], tasks: [], metadata: {} },
    ];
    const prior = [
      "successor reuse EOF",
      "paused head",
      "lagging REST",
      "older than pause",
      "compacted",
      "foreign run",
      "boundary fallback",
    ].includes(ending);
    const delayed = [
      "paused head",
      "older than pause",
      "unrelated head",
      "foreign run",
    ].includes(ending);
    const handoff = ending === "next turn" || ending === "external turn";
    if (ending === "pause tool call")
      clientMockState.getHistory.mockResolvedValue(
        checkpoint(paused.slice(0, 1)),
      );
    const earlier = {
      type: "human",
      id: "earlier",
      content: "older question",
      additional_kwargs: { run_id: "older" },
    };
    if (ending.endsWith("rollback EOF") || ending === "older visible EOF")
      clientMockState.getHistory.mockResolvedValue(checkpoint([earlier]));
    if (prior) clientMockState.getHistory.mockResolvedValue(checkpoint(paused));
    const readbacks: string[][] = [];
    const { result, queryClient, unmount } = renderThread((state) => {
      readbacks.push(state.messages.map((message) => message.id ?? ""));
    });
    try {
      await flushFrames();
      const total = ending === "overlap" ? 2 : 1;
      if (ending === "overlap") {
        const history = (ready: boolean) => [
          {
            values: {
              messages: [
                { type: "human", id: humanId, content: "paused" },
                ...(ready
                  ? [
                      {
                        type: "ai",
                        id: "requested",
                        content: "approval requested",
                      },
                    ]
                  : []),
              ],
            },
            next: [],
            tasks: [],
            metadata: {},
          },
        ];
        clientMockState.getHistory
          .mockImplementationOnce(async () => history(false))
          .mockImplementationOnce(async () => {
            await held;
            return history(true);
          });
        await act(async () =>
          result.current.sendMessage("thread-1", { text: "ask", files: [] }),
        );
        await flushFrames();
        expect(
          clientMockState.getHistory.mock.calls.length,
        ).toBeGreaterThanOrEqual(2);
      }
      const resumed = ["single answer", "compacted"].includes(ending)
        ? [answer]
        : [
            ...(prior
              ? paused
              : [{ type: "human", id: humanId, content: "paused" }]),
            answer,
          ];
      let successor: unknown[] = [];
      if (
        [
          "inherited waiting",
          "only older turns",
          "different older progress",
          "older progress",
          "inherited extension EOF",
          "answered pause extension EOF",
          "pause extension EOF",
          "unlisted delay",
          "older listing EOF",
          "second pause EOF",
          "later lookup EOF",
          "permanently old",
          "delayed reuse",
          "successor reuse EOF",
          "partial rollback EOF",
          "tool rollback EOF",
          "previously reused EOF",
          "older visible EOF",
          "detail pause EOF",
          "indexed lookup EOF",
          "inherited successor EOF",
          "two approvals EOF",
          "reused tool EOF",
          "partial index EOF",
          "compacted handoff EOF",
          "compacted marker EOF",
        ].includes(ending)
      ) {
        const tool = {
          type: "tool",
          id: "executed",
          tool_call_id: "tool-1",
          content: "approved",
        };
        const original = [paused[0], tool, { ...answer, run_id: "paused" }];
        const earlierAnswer = {
          type: "ai",
          id: "prior",
          run_id: "older",
          content: "older answer",
        };
        const old = [earlier, { ...tool, id: "old-tool" }, earlierAnswer];
        if (
          ending === "different older progress" ||
          ending === "only older turns"
        ) {
          clientMockState.getHistory
            .mockResolvedValueOnce([])
            .mockResolvedValueOnce(checkpoint([{ ...earlier, id: "oldest" }]))
            .mockResolvedValue(checkpoint(old));
        } else if (ending === "older progress") {
          clientMockState.getHistory
            .mockResolvedValueOnce([])
            .mockResolvedValueOnce(checkpoint([earlier]))
            .mockResolvedValue(checkpoint(old));
        } else if (ending.endsWith("extension EOF")) {
          const pause = [
            paused[0],
            tool,
            {
              ...answer,
              run_id:
                ending === "inherited extension EOF" ? "paused" : "resumed",
              tool_calls: [
                { id: "pending-tool", name: "fixture_tool", args: {} },
              ],
            },
          ];
          clientMockState.getHistory
            .mockResolvedValueOnce(checkpoint(pause))
            .mockImplementation(async () => {
              if (ending === "answered pause extension EOF") {
                readingExtension = true;
                await held;
              }
              return checkpoint([
                ...pause,
                { ...tool, id: "pending-result", tool_call_id: "pending-tool" },
                {
                  ...answer,
                  id: "foreign",
                  run_id: "paused",
                  tool_calls: [
                    { id: "later-tool", name: "fixture_tool", args: {} },
                  ],
                },
              ]);
            });
        } else if (ending === "inherited waiting") {
          clientMockState.getHistory
            .mockResolvedValueOnce([])
            .mockResolvedValue(
              checkpoint([
                paused[0],
                tool,
                {
                  ...answer,
                  run_id: "paused",
                  tool_calls: [
                    { id: "next-call", name: "fixture_tool", args: {} },
                  ],
                },
              ]),
            );
        } else if (
          ending === "second pause EOF" ||
          ending === "older listing EOF"
        ) {
          clientMockState.getHistory.mockResolvedValue(
            checkpoint([
              paused[0],
              ...(ending === "second pause EOF"
                ? [
                    {
                      ...answer,
                      id: "prior-request",
                      run_id: "paused",
                      tool_calls: [
                        { id: "prior-tool", name: "fixture_tool", args: {} },
                      ],
                    },
                    {
                      ...tool,
                      id: "prior-result",
                      tool_call_id: "prior-tool",
                      run_id: "paused",
                    },
                    {
                      ...answer,
                      id: "request",
                      run_id: "paused",
                      tool_calls: [
                        { id: "tool-1", name: "fixture_tool", args: {} },
                      ],
                    },
                  ]
                : []),
              ...original.slice(1),
            ]),
          );
        } else if (
          ending === "delayed reuse" ||
          ending === "permanently old" ||
          ending === "unlisted delay"
        ) {
          clientMockState.getHistory
            .mockResolvedValueOnce([])
            .mockResolvedValue(checkpoint(old));
        } else if (ending === "successor reuse EOF") {
          clientMockState.getHistory.mockResolvedValue(
            checkpoint([...paused, ...original.slice(1), ...old]),
          );
        } else if (ending.endsWith("rollback EOF")) {
          clientMockState.getHistory
            .mockResolvedValueOnce(
              checkpoint([
                earlier,
                earlierAnswer,
                paused[0],
                tool,
                ...(ending.startsWith("partial")
                  ? [{ ...answer, id: "intermediate", run_id: "resumed" }]
                  : []),
                { ...answer, run_id: "paused" },
              ]),
            )
            .mockResolvedValue(checkpoint([earlier, earlierAnswer]));
        } else if (ending === "previously reused EOF") {
          clientMockState.getHistory.mockResolvedValue(
            checkpoint([
              earlier,
              { ...tool, id: "old-tool" },
              earlierAnswer,
              ...original,
            ]),
          );
        } else if (ending === "older visible EOF") {
          clientMockState.getHistory
            .mockResolvedValueOnce(
              checkpoint([
                earlier,
                earlierAnswer,
                paused[0],
                tool,
                { ...answer, run_id: "resumed" },
              ]),
            )
            .mockResolvedValue(checkpoint([earlier, earlierAnswer]));
        } else if (
          ending === "detail pause EOF" ||
          ending === "later lookup EOF" ||
          ending === "two approvals EOF" ||
          ending === "inherited successor EOF"
        ) {
          clientMockState.getHistory.mockResolvedValue(
            checkpoint([
              paused[0],
              tool,
              {
                ...answer,
                run_id: "resumed",
                tool_calls: [
                  { id: "next-call", name: "fixture_tool", args: {} },
                ],
              },
              {
                ...tool,
                id: "next-result",
                tool_call_id: "next-call",
                run_id: "paused",
              },
              ...(ending === "later lookup EOF"
                ? [
                    {
                      ...answer,
                      id: "after",
                      run_id: "paused",
                      tool_calls: [
                        { id: "later-lookup", name: "search", args: {} },
                      ],
                    },
                    {
                      ...tool,
                      id: "after-result",
                      tool_call_id: "later-lookup",
                      run_id: "paused",
                    },
                  ]
                : []),
              {
                ...answer,
                id: "second-answer",
                run_id:
                  ending === "two approvals EOF" ? "other-session" : "paused",
              },
            ]),
          );
        } else if (ending === "indexed lookup EOF") {
          clientMockState.getHistory.mockResolvedValue(
            checkpoint([
              paused[0],
              tool,
              {
                ...answer,
                id: "looking",
                run_id: "resumed",
                tool_calls: [{ id: "lookup", name: "search", args: {} }],
              },
              {
                ...tool,
                id: "looked-up",
                tool_call_id: "lookup",
                run_id: "paused",
              },
              {
                ...answer,
                run_id: "paused",
                tool_calls: [
                  { id: "next-call", name: "fixture_tool", args: {} },
                ],
              },
            ]),
          );
        } else if (ending === "compacted marker EOF") {
          clientMockState.getHistory.mockResolvedValue(
            checkpoint([
              { ...tool, run_id: "paused" },
              { ...answer, run_id: "paused" },
            ]),
          );
        } else if (ending === "compacted handoff EOF") {
          clientMockState.getHistory
            .mockResolvedValueOnce(checkpoint(original))
            .mockResolvedValue(
              checkpoint([
                tool,
                answer,
                { type: "human", id: "later", content: "follow-up" },
                { type: "ai", id: "foreign", content: "other answer" },
              ]),
            );
        } else {
          const lookup = { id: "lookup", name: "search", args: {} };
          clientMockState.getHistory.mockResolvedValue(
            checkpoint([
              paused[0],
              tool,
              ...(ending === "reused tool EOF"
                ? [
                    {
                      ...answer,
                      run_id: "resumed",
                      tool_calls: [{ ...lookup, id: "tool-1" }],
                    },
                  ]
                : [
                    {
                      type: "ai",
                      id: "intermediate",
                      run_id: "resumed",
                      content: "looking up",
                      tool_calls: [lookup],
                    },
                    {
                      type: "tool",
                      id: "searched",
                      tool_call_id: lookup.id,
                      content: "found",
                    },
                    { ...answer, run_id: "paused" },
                  ]),
            ]),
          );
        }
      } else if (ending === "steered approval EOF") {
        clientMockState.getHistory.mockResolvedValue(
          checkpoint([
            paused[0],
            {
              type: "tool",
              id: "executed",
              tool_call_id: "tool-1",
              content: "approved",
            },
            {
              type: "ai",
              id: "working",
              run_id: "resumed",
              content: "working",
            },
            steerReceipt("resumed"),
            { ...answer, run_id: "paused" },
            { type: "human", id: "external", content: "next question" },
            { type: "ai", id: "other", content: "other answer" },
          ]),
        );
      } else if (ending.endsWith("tool fallback EOF")) {
        clientMockState.getHistory.mockResolvedValue(
          checkpoint([
            paused[0],
            {
              type: "tool",
              id: "result",
              tool_call_id: ending.startsWith("approved")
                ? "tool-1"
                : "unrelated",
              content: "ok",
              run_id: "paused",
            },
            { ...answer, run_id: "paused" },
          ]),
        );
      } else if (unreadable) {
        clientMockState.getHistory.mockResolvedValue(
          checkpoint([
            { type: "human", id: "previous-human", content: "previous" },
            { type: "ai", id: "previous-answer", content: "unrelated" },
          ]),
        );
      } else if (ending === "pause tool call") {
        clientMockState.getHistory.mockResolvedValueOnce([]).mockResolvedValue(
          checkpoint([
            paused[0],
            {
              type: "ai",
              id: "pending",
              content: "approval required",
              run_id: "paused",
              tool_calls: [{ id: "tool-1", name: "fixture_tool", args: {} }],
            },
          ]),
        );
      } else if (handoff) {
        clientMockState.getHistory
          .mockResolvedValueOnce([])
          .mockImplementation(async () => {
            await held;
            return checkpoint([...resumed, ...successor]);
          });
      } else if (ending === "lagging REST") {
        clientMockState.getHistory
          .mockResolvedValueOnce(checkpoint(resumed))
          .mockResolvedValue(checkpoint(paused));
      } else if (ending === "older than pause") {
        clientMockState.getHistory.mockResolvedValue(
          checkpoint(paused.slice(0, -1)),
        );
      } else if (ending === "foreign run") {
        clientMockState.getHistory.mockResolvedValue(
          checkpoint([
            ...paused,
            { ...answer, id: "foreign", run_id: "previous-run" },
          ]),
        );
      } else if (
        [
          "unrelated head",
          "repeated unrelated head",
          "late attribution",
        ].includes(ending)
      ) {
        clientMockState.getHistory.mockResolvedValueOnce([]).mockResolvedValue(
          checkpoint([
            { type: "human", id: "other", content: "other" },
            { type: "ai", id: "previous", content: "previous" },
          ]),
        );
      } else if (ending !== "paused head")
        clientMockState.getHistory.mockResolvedValue(checkpoint(resumed));
      let accepted!: boolean;
      await act(async () => {
        accepted = await result.current.submitHitlApproval(
          "thread-1",
          request,
          [response],
        );
      });
      await flushFrames();
      expect(accepted).toBe(true);
      expect(clientMockState.stream).toHaveBeenCalledTimes(total);
      if (handoff) {
        expect(readbacks).toEqual([]);
        if (ending === "external turn") {
          successor = [
            { type: "human", id: "external", content: "another question" },
            { type: "ai", id: "followup", content: "another answer" },
          ];
          clientMockState.listRuns.mockResolvedValue([
            {
              ...ACTIVE_RUN,
              run_id: "following",
              kwargs: { input: { messages: [successor[0]] } },
            } as Run,
            { ...ACTIVE_RUN, run_id: "resumed", status: "success" } as Run,
          ]);
          clientMockState.joinStream.mockImplementationOnce(async function* () {
            yield {
              event: "custom",
              data: new RunStreamEnded("thread-1", "following"),
            };
          });
          await act(async () =>
            queryClient.invalidateQueries({
              queryKey: ["thread", "thread-1"],
              exact: true,
            }),
          );
          await flushFrames();
          expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
        } else {
          clientMockState.stream.mockImplementationOnce(
            async function* (_thread, _assistant, options) {
              successor = [
                options.input.messages[0],
                { type: "ai", id: "followup", content: "next answer" },
              ];
              options.onRunCreated({
                thread_id: "thread-1",
                run_id: "following",
              });
              yield {
                event: "custom",
                data: new RunStreamEnded("thread-1", "following"),
              };
            },
          );
          await act(async () =>
            result.current.sendMessage("thread-1", { text: "next", files: [] }),
          );
        }
        release();
        await flushFrames();
        expect(clientMockState.stream).toHaveBeenCalledTimes(
          ending === "external turn" ? 1 : 2,
        );
        expect(readbacks.map((messages) => messages.at(-1))).toEqual([
          "resume-answer",
          "followup",
        ]);
        return;
      }
      if (ending !== "answered pause extension EOF") release();
      await flushFrames();
      if (["single answer", "compacted"].includes(ending))
        expect(readbacks).toEqual([["resume-answer"]]);
      if (
        ending === "late attribution" ||
        ending === "repeated unrelated head"
      ) {
        await act(async () => {
          await rs.advanceTimersByTimeAsync(3100);
        });
        await flushFrames();
        expect(readbacks).toEqual([]);
        if (ending === "late attribution")
          clientMockState.getHistory.mockResolvedValue(checkpoint(resumed));
      }
      if (delayed || ending === "pause tool call") {
        expect(readbacks).toEqual([]);
        clientMockState.getHistory.mockResolvedValue(checkpoint(resumed));
      }
      const waiting = [
        "inherited extension EOF",
        "answered pause extension EOF",
        "pause extension EOF",
        "inherited waiting",
        "later lookup EOF",
        "inherited successor EOF",
        "indexed lookup EOF",
        "detail pause EOF",
      ].includes(ending);
      const done = {
        ...ACTIVE_RUN,
        thread_id: "thread-1",
        run_id: "resumed",
        status: waiting ? "waiting_for_input" : "success",
      } as unknown as Run;
      if (ending === "detail pause EOF")
        clientMockState.getRun.mockResolvedValue(done);
      clientMockState.listRuns.mockResolvedValue(
        ending === "detail pause EOF" ? [] : [done],
      );
      await act(async () => {
        await queryClient.invalidateQueries({
          queryKey: ["thread", "thread-1"],
        });
      });
      await flushFrames();
      if (ending === "answered pause extension EOF") {
        expect(readbacks).toEqual([]);
        expect(readingExtension).toBe(true);
        const runStatus = () =>
          queryClient.getQueryData<Run[]>(["thread", "thread-1"])?.[0]?.status;
        expect(runStatus()).toBe("waiting_for_input");
        clientMockState.listRuns.mockResolvedValue([
          { ...done, status: "success" } as Run,
        ]);
        await act(async () =>
          queryClient.invalidateQueries({ queryKey: ["thread", "thread-1"] }),
        );
        await flushFrames();
        expect(runStatus()).toBe("success");
        release();
        await flushFrames();
      }
      if (
        ending === "delayed reuse" ||
        ending === "unlisted delay" ||
        ending.endsWith("older progress")
      ) {
        await act(async () => {
          await rs.advanceTimersByTimeAsync(3500);
        });
        expect(readbacks).toEqual([]);
        clientMockState.getHistory.mockResolvedValue(
          checkpoint([
            earlier,
            {
              type: "tool",
              id: "old-tool",
              tool_call_id: "tool-1",
              content: "prior",
            },
            { type: "ai", id: "prior", content: "older answer" },
            paused[0],
            {
              type: "tool",
              id: "executed",
              tool_call_id: "tool-1",
              content: "approved",
            },
            answer,
          ]),
        );
      }
      if (ending === "tagged after EOF" || ending === "tagged after end") {
        expect(readbacks).toEqual([]);
        clientMockState.getHistory.mockResolvedValue(checkpoint(resumed));
      }
      await act(async () => {
        await rs.advanceTimersByTimeAsync(46000);
      });
      await flushFrames();
      expect(result.current.tokenUsageRun.settledRunId).toBe("resumed");
      expect(result.current.thread.isLoading).toBe(false);
      clientMockState.stream.mockImplementationOnce(() => {
        throw Object.assign(new Error("Fixture rejects next request"), {
          status: 409,
        });
      });
      await act(async () =>
        result.current.sendMessage("thread-1", {
          text: "next ordinary prompt",
          files: [],
        }),
      );
      await flushFrames();
      expect(clientMockState.stream).toHaveBeenCalledTimes(total + 1);
      expect(readbacks).toHaveLength(total);
      if (ending === "overlap") expect(readbacks[0]).toContain("requested");
      if (
        ending === "repeated unrelated head" ||
        ending === "unowned EOF" ||
        ending === "unowned end" ||
        ending === "only older turns" ||
        ending === "permanently old" ||
        ending === "unrelated tool fallback EOF"
      )
        expect(readbacks).toEqual([[]]);
      else expect(readbacks.at(-1)?.at(-1)).toBe("resume-answer");
    } finally {
      unmount();
      queryClient.clear();
    }
  },
);

// The same run markers can describe a lookup on either side of the pause.
// Only the second accepted approval identifies the request it answered.
test.each([
  "before",
  "after",
  "before (another tab)",
  "before (late signal)",
  "after (late signal)",
  "before (metadata)",
  "after (metadata)",
])(
  "keeps the first pause when the lookup runs %s a second approval",
  async (order) => {
    const request = (id: string) => ({
      version: 1 as const,
      kind: "hitl_approval" as const,
      request_id: id,
      actions: [
        {
          tool_call_id: id,
          tool_name: "fixture_tool",
          request_id: id,
          args_summary: "fixture",
        },
      ],
      allowed_decisions: ["approve" as const],
      pending_tool_call_ids: [id],
    });
    const response = (id: string) => ({
      version: 1 as const,
      kind: "human_input_response" as const,
      source: "hitl_approval" as const,
      request_id: id,
      tool_call_id: id,
      response_kind: "option" as const,
      option_id: "approve" as const,
      value: "",
    });
    const waiting = (run_id: string) =>
      ({
        ...ACTIVE_RUN,
        thread_id: "thread-1",
        run_id,
        status: "waiting_for_input",
      }) as unknown as Run;
    const step = (id: string, run_id: string) => [
      {
        type: "ai",
        id,
        content: id,
        run_id,
        tool_calls: [{ id, name: "fixture_tool", args: {} }],
      },
      {
        type: "tool",
        id: id + "-result",
        content: "ok",
        tool_call_id: id,
        run_id: "parent",
      },
    ];
    const next = order.startsWith("after") ? "left" : "right";
    const paused = waiting("first-run");
    if (order.includes("metadata"))
      paused.metadata = { hitl_approval: request(next) };
    const queued: Array<() => void> = [];
    if (order.includes("(")) {
      // Separate documents have no shared window listeners.
      const dispatch = window.dispatchEvent.bind(window);
      rs.spyOn(window, "dispatchEvent").mockImplementation((event) =>
        event.type.startsWith("deerflow:approval:") ? true : dispatch(event),
      );
      const channels = new Set<TabChannel>();
      class TabChannel {
        onmessage?: (event: MessageEvent) => void;
        constructor(readonly name: string) {
          channels.add(this);
        }
        postMessage(data: unknown) {
          for (const channel of channels) {
            if (channel === this || channel.name !== this.name) continue;
            const emit = () => {
              if (channels.has(channel))
                channel.onmessage?.(new MessageEvent("message", { data }));
            };
            if (order.includes("metadata")) continue;
            if (order.includes("late signal")) queued.push(emit);
            else emit();
          }
        }
        close() {
          channels.delete(this);
        }
      }
      rs.stubGlobal("BroadcastChannel", TabChannel);
    }
    const messages = [
      {
        type: "human",
        id: "user",
        content: "go",
        additional_kwargs: { run_id: "parent" },
      },
      {
        type: "tool",
        id: "done",
        tool_call_id: "first",
        content: "ok",
        run_id: "parent",
      },
      ...step("left", "first-run"),
      ...step("right", "parent"),
      { type: "ai", id: "answer", content: "complete", run_id: "parent" },
    ];
    let release!: () => void;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    clientMockState.listRuns.mockResolvedValue([waiting("parent")]);
    const received: string[] = [];
    const first = renderThread((state) =>
      received.push(state.messages.at(-1)?.id ?? ""),
    );
    let second: ReturnType<typeof renderThread> | undefined;
    try {
      await flushFrames();
      clientMockState.stream.mockImplementationOnce(
        async function* (_t, _a, options) {
          options.onRunCreated({ thread_id: "thread-1", run_id: "first-run" });
          clientMockState.listRuns.mockResolvedValue([paused]);
          clientMockState.getHistory.mockImplementation(async () => {
            await held;
            return [
              { values: { messages }, next: [], tasks: [], metadata: {} },
            ];
          });
          yield {
            event: "custom",
            data: new RunStreamEnded("thread-1", "first-run"),
          };
        },
      );
      await act(async () => {
        expect(
          await first.result.current.submitHitlApproval(
            "thread-1",
            request("first"),
            [response("first")],
          ),
        ).toBe(true);
      });
      await flushFrames();
      second = renderThread();
      await flushFrames();
      clientMockState.stream.mockImplementationOnce(
        async function* (_t, _a, options) {
          options.onRunCreated({ thread_id: "thread-1", run_id: "second-run" });
          clientMockState.listRuns.mockResolvedValue([
            { ...paused, run_id: "second-run", status: "success" } as Run,
            paused,
          ]);
          yield {
            event: "custom",
            data: new RunStreamEnded("thread-1", "second-run"),
          };
        },
      );
      await act(async () => {
        expect(
          await second!.result.current.submitHitlApproval(
            "thread-1",
            request(next),
            [response(next)],
          ),
        ).toBe(true);
      });
      release();
      await flushFrames();
      if (order.includes("late signal")) {
        expect(queued.length).toBeGreaterThan(0);
        expect(received).toEqual([]);
        await act(async () => {
          await rs.advanceTimersByTimeAsync(500);
          queued.forEach((emit) => emit());
        });
      }
      await act(async () => {
        await rs.advanceTimersByTimeAsync(46000);
      });
      expect(clientMockState.stream).toHaveBeenCalledTimes(2);
      expect(received).toEqual([next]);
    } finally {
      release();
      second?.unmount();
      second?.queryClient.clear();
      first.unmount();
      first.queryClient.clear();
    }
  },
);

const saveHistoryCases = [
  "dynamic save",
  "hidden next turn",
  "after hidden prompt",
  "steered save",
  "success",
  "error",
  "stale",
  "partial",
  "empty",
  "previous",
  "revised",
  "final error",
  "late write",
  "late empty",
  "lost headers unbound",
  "lost headers delayed",
  "lost headers idle",
  "lost headers detail",
  "lost headers rejoin",
  "end empty",
  "end partial",
  "stream error",
  "silent",
  "lost headers",
  "next turn",
  "concurrent admission",
  "slow SDK",
  "failed read",
  "transient failure",
  "cached success",
  "busy",
  "superseded",
  "unmounted",
  "timeout",
];
test.each(saveHistoryCases)(
  "a bootstrap save reconciles %s history at completion",
  async (mode) => {
    clientMockState.listRuns.mockResolvedValue([]);
    let terminal = false;
    let failed = false;
    let written = false;
    const cleanEnd = mode.startsWith("end ");
    let release!: () => void;
    const pending = new Promise<void>((resolve) => {
      release = resolve;
    });
    let currentId = "";
    if (mode === "lost headers rejoin") {
      clientMockState.joinStream.mockImplementationOnce(async function* () {
        yield {
          event: "custom",
          data: new RunStreamEnded("thread-1", "run-active"),
        };
      });
    }
    if (mode === "concurrent admission") {
      clientMockState.joinStream.mockImplementationOnce(async function* () {
        yield {
          event: "custom",
          data: new RunStreamEnded("thread-1", "next"),
        };
      });
    }
    clientMockState.stream.mockImplementationOnce(async function* (
      _thread,
      _assistant,
      options: {
        signal: AbortSignal;
        input: { messages: { id: string }[] };
        onRunCreated: (meta: { thread_id: string; run_id: string }) => void;
      },
    ) {
      currentId = options.input.messages[0]!.id;
      if (mode.startsWith("lost headers")) throw new TypeError("lost response");
      options.onRunCreated({ thread_id: "thread-1", run_id: "run-active" });
      if (mode === "stream error") throw new TypeError("connection lost");
      if (mode === "silent") {
        await new Promise<void>((_, reject) =>
          options.signal.addEventListener(
            "abort",
            () => reject(new DOMException("Aborted", "AbortError")),
            { once: true },
          ),
        );
      }
      yield {
        event: "custom",
        data: cleanEnd
          ? new RunStreamEnded("thread-1", "run-active")
          : new RunStreamUnavailable("thread-1", "run-active"),
      };
    });
    clientMockState.getHistory.mockImplementation(async () => {
      if (
        !currentId ||
        (!written && (mode === "end empty" || mode === "late empty"))
      )
        return [];
      if (!terminal && mode === "slow SDK") {
        await pending;
        return [
          {
            values: {
              messages: [{ type: "human", id: currentId, content: "save" }],
            },
          },
        ];
      }
      if (!terminal && mode === "empty") return [];
      if (terminal && mode === "transient failure" && !failed) {
        failed = true;
        throw new Error("temporarily unavailable");
      }
      if (terminal && mode === "failed read")
        throw new Error("history unavailable");
      if (terminal && ["superseded", "unmounted", "timeout"].includes(mode))
        await pending;
      const previous = mode === "stale" || (!terminal && mode === "previous");
      const complete =
        (written && mode !== "cached success") ||
        (!terminal &&
          (mode === "cached success" || mode === "transient failure")) ||
        previous ||
        mode === "success" ||
        mode === "error" ||
        mode === "revised" ||
        mode === "final error";
      return [
        {
          values: {
            messages: [
              ...(mode === "after hidden prompt"
                ? [
                    {
                      type: "human",
                      id: "old",
                      content: "save",
                      additional_kwargs: { hide_from_ui: true },
                    },
                  ]
                : []),
              ...(mode === "dynamic save"
                ? injectedContext(currentId, true)
                : []),
              {
                type: "human",
                id: previous ? "old" : currentId + "__user",
                content: "save",
                additional_kwargs: { hide_from_ui: true },
              },
              ...(mode === "steered save"
                ? [steerReceipt("run-active", true)]
                : []),
              ...(mode === "hidden next turn" && terminal
                ? [
                    {
                      type: "human",
                      id: "next",
                      content: "save",
                      additional_kwargs: { hide_from_ui: true },
                    },
                  ]
                : []),
              ...(mode === "next turn" && terminal
                ? [{ type: "human", id: "next", content: "another save" }]
                : []),
              {
                type: "tool",
                name: "setup_agent",
                tool_call_id: "save",
                content: mode,
                status:
                  previous ||
                  (terminal &&
                    (mode === "final error" || mode === "transient failure")) ||
                  mode === "error" ||
                  (!terminal && mode === "revised")
                    ? "error"
                    : "success",
              },
            ].slice(0, complete ? undefined : 1),
          },
          next: [],
          tasks: [],
          metadata: {},
          created_at: "2026-11-27T00:00:00Z",
          checkpoint: {
            thread_id: "thread-1",
            checkpoint_ns: "",
            checkpoint_id: "c",
          },
          parent_checkpoint: null,
        },
      ];
    });
    const client = new QueryClient();
    const onFinish = rs.fn();
    const onAdmission = rs.fn();
    const { result, unmount, rerender } = renderHook(
      (view: string | undefined) =>
        useThreadStream({
          threadId: view,
          context: { mode: "flash", is_bootstrap: true },
          onFinish,
        }),
      {
        wrapper: createWrapper(client),
        initialProps: mode === "lost headers" ? "thread-1" : undefined,
      },
    );
    try {
      await flushFrames();
      await act(async () =>
        result.current.sendMessage(
          "thread-1",
          { text: "save", files: [] },
          undefined,
          { additionalKwargs: { hide_from_ui: true }, onAdmission },
        ),
      );
      await flushFrames();
      expect(onFinish).not.toHaveBeenCalled();
      if (mode === "stream error") {
        expect(result.current.isResolvingRun).toBe(true);
        await act(async () =>
          result.current.sendMessage("thread-1", { text: "next", files: [] }),
        );
        expect(clientMockState.stream).toHaveBeenCalledTimes(1);
      } else if (mode !== "silent" && !mode.startsWith("lost headers"))
        expect(clientMockState.getHistory).toHaveBeenCalled();
      if (mode.startsWith("lost headers")) {
        expect(result.current.isResolvingRun).toBe(true);
        await act(async () =>
          result.current.sendMessage("thread-1", { text: "next", files: [] }),
        );
        expect(clientMockState.stream).toHaveBeenCalledTimes(1);
        expect(onAdmission).not.toHaveBeenCalled();
        if (
          mode === "lost headers delayed" ||
          mode === "lost headers detail" ||
          mode === "lost headers idle"
        ) {
          for (const ms of [2100, 4100, 8100, 16100]) {
            await act(async () => {
              await rs.advanceTimersByTimeAsync(ms);
            });
            await flushFrames();
          }
          expect(result.current.isResolvingRun).toBe(false);
          if (mode === "lost headers detail") {
            clientMockState.stream.mockImplementationOnce(
              async function* (_thread, _assistant, options) {
                options.onRunCreated({ thread_id: "thread-1", run_id: "next" });
                await pending;
                yield {
                  event: "custom",
                  data: new RunStreamEnded("thread-1", "next"),
                };
              },
            );
          } else if (mode === "lost headers delayed") {
            clientMockState.stream.mockImplementationOnce(() => {
              throw Object.assign(new Error("busy"), { status: 409 });
            });
          }
          if (mode !== "lost headers idle") {
            await act(async () =>
              result.current.sendMessage("thread-1", {
                text: "next",
                files: [],
              }),
            );
            await flushFrames();
            expect(clientMockState.stream).toHaveBeenCalledTimes(2);
            expect(onFinish).not.toHaveBeenCalled();
          }
        }
      } else {
        expect(onAdmission).toHaveBeenCalledTimes(1);
        expect(onAdmission).toHaveBeenCalledWith(true);
      }
      clientMockState.listRuns.mockImplementation(async () => {
        terminal = true;
        if (!mode.startsWith("late ") && mode !== "busy") written = true;
        return [
          ...(mode === "concurrent admission"
            ? [{ ...ACTIVE_RUN, run_id: "next", thread_id: "thread-1" }]
            : []),
          {
            ...ACTIVE_RUN,
            thread_id: "thread-1",
            status: mode === "lost headers rejoin" ? "running" : "success",
            kwargs: { input: { messages: [{ id: currentId }] } },
          } as Run,
        ];
      });
      if (cleanEnd) written = true;
      if (mode === "lost headers idle") {
        await act(async () => {
          await rs.advanceTimersByTimeAsync(31_000);
        });
      } else if (mode === "lost headers detail") {
        const save = {
          ...ACTIVE_RUN,
          thread_id: "thread-1",
          kwargs: { input: { messages: [{ id: currentId }] } },
        } as Run;
        const next = { ...ACTIVE_RUN, thread_id: "thread-1", run_id: "next" };
        clientMockState.getRun.mockResolvedValue(save);
        for (const list of [[next, save], [next]]) {
          clientMockState.listRuns.mockResolvedValue(list);
          await act(async () => {
            await client.invalidateQueries({
              queryKey: ["thread", "thread-1"],
              exact: true,
            });
          });
          await flushFrames();
          expect(onFinish).not.toHaveBeenCalled();
        }
        terminal = written = true;
        clientMockState.getRun.mockResolvedValue({
          ...save,
          status: "success",
        });
      } else if (
        mode === "silent" ||
        mode === "stream error" ||
        mode.startsWith("lost headers")
      ) {
        await act(async () => {
          await client.invalidateQueries({
            queryKey: ["thread", "thread-1"],
            exact: true,
          });
        });
        await flushFrames();
      }
      await act(async () => {
        await rs.advanceTimersByTimeAsync(mode === "silent" ? 46000 : 4100);
      });
      await flushFrames();
      if (!cleanEnd) expect(terminal).toBe(true);
      if (mode === "busy") {
        expect(result.current.isResolvingRun).toBe(true);
        const sent = rs.fn();
        await act(async () => {
          await result.current.sendMessage(
            "thread-1",
            { text: "next", files: [] },
            undefined,
            { onSent: sent },
          );
        });
        expect(sent).not.toHaveBeenCalled();
      }
      if (mode.startsWith("late ") || mode === "busy") {
        expect(onFinish).not.toHaveBeenCalled();
        written = true;
        await act(async () => {
          await rs.advanceTimersByTimeAsync(3100);
        });
        await flushFrames();
      }
      if (
        [
          "stale",
          "next turn",
          "hidden next turn",
          "failed read",
          "transient failure",
          "cached success",
        ].includes(mode)
      ) {
        await act(async () => {
          await rs.advanceTimersByTimeAsync(3100);
        });
        await flushFrames();
      }
      expect(clientMockState.stream).toHaveBeenCalledTimes(
        mode === "lost headers delayed" || mode === "lost headers detail"
          ? 2
          : 1,
      );
      if (mode === "slow SDK") {
        expect(onFinish).toHaveBeenCalledTimes(1);
        release();
        await flushFrames();
      }
      if (["unmounted", "superseded", "timeout"].includes(mode)) {
        expect(onFinish).not.toHaveBeenCalled();
        expect(clientMockState.getHistory.mock.calls.length).toBeGreaterThan(1);
        if (mode === "unmounted") unmount();
        if (mode === "superseded") {
          rerender("another-thread");
          await flushFrames();
        }
        if (mode === "timeout") {
          await act(async () => {
            await rs.advanceTimersByTimeAsync(45_000);
          });
          expect(onFinish).toHaveBeenCalledTimes(1);
        }
        release();
        await flushFrames();
        if (mode !== "timeout") {
          expect(onFinish).not.toHaveBeenCalled();
          return;
        }
      }
      expect(onFinish).toHaveBeenCalledTimes(1);
      expect(result.current.isResolvingRun).toBe(false);
      const head = onFinish.mock.calls[0]![0] as { messages: Message[] };
      expect(getToolResultStatus(head.messages, "setup_agent")).toBe(
        [
          "stale",
          "next turn",
          "hidden next turn",
          "failed read",
          "timeout",
        ].includes(mode)
          ? "pending"
          : ["error", "final error", "transient failure"].includes(mode)
            ? "error"
            : "success",
      );
      if (mode === "concurrent admission") {
        expect(clientMockState.joinStream).toHaveBeenCalledWith(
          "thread-1",
          "next",
          expect.anything(),
        );
      }
      if (mode === "lost headers detail") {
        expect(
          clientMockState.getRun.mock.calls.some(
            ([, id]) => id === "run-active",
          ),
        ).toBe(true);
        release();
        await flushFrames();
        // A stale list must not reconnect the already completed Save.
        clientMockState.listRuns.mockResolvedValue([
          { ...ACTIVE_RUN, thread_id: "thread-1" },
        ]);
        await act(async () => {
          await client.invalidateQueries({
            queryKey: ["thread", "thread-1"],
            exact: true,
          });
        });
        await flushFrames();
        expect(clientMockState.joinStream).not.toHaveBeenCalled();
        expect(onFinish).toHaveBeenCalledTimes(1);
      }
      if (mode === "busy") {
        clientMockState.stream.mockImplementationOnce(
          async function* (_thread, _assistant, options) {
            options.onRunCreated({ thread_id: "thread-1", run_id: "next" });
            yield {
              event: "custom",
              data: new RunStreamUnavailable("thread-1", "next"),
            };
          },
        );
        await act(async () =>
          result.current.sendMessage("thread-1", { text: "next", files: [] }),
        );
        expect(clientMockState.stream).toHaveBeenCalledTimes(2);
        expect(onFinish).toHaveBeenCalledTimes(1);
      }
    } finally {
      unmount();
      client.clear();
    }
  },
);

test.each([
  "unconfirmed",
  "ended",
  "successor",
  "successor with inputs",
  "another pointer",
])(
  "Stop aborts the new POST while an earlier unavailable run is %s",
  async (mode) => {
    window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    clientMockState.listRuns.mockResolvedValue([]);
    clientMockState.joinStream.mockImplementationOnce(async function* () {
      yield {
        event: "custom",
        data: new RunStreamUnavailable("thread-1", "run-active"),
      };
    });
    let signal!: AbortSignal;
    clientMockState.stream.mockImplementationOnce(async function* (
      _thread,
      _agent,
      options: { signal: AbortSignal },
    ) {
      signal = options.signal;
      await new Promise<void>((resolve) =>
        signal.addEventListener("abort", () => resolve()),
      );
      yield { event: "values", data: { messages: [] } };
    });
    const withInputs = mode === "successor with inputs";
    let activeInput: string | undefined;
    let confirmed = false;
    if (withInputs) {
      const original = fetch;
      rs.stubGlobal(
        "fetch",
        async (input: RequestInfo | URL, init?: RequestInit) => {
          const url = input instanceof Request ? input.url : String(input);
          if (url.endsWith("/api/features"))
            return Response.json({ run_inputs: true });
          if (url.endsWith("/thread-1/inputs")) {
            confirmed = !!activeInput;
            return Response.json({ items: [], active_run_id: activeInput });
          }
          return original(input, init);
        },
      );
    }
    const { result, unmount } = renderThread(
      undefined,
      undefined,
      withInputs ? "test-account" : undefined,
    );
    try {
      await flushFrames();
      expect(result.current.thread.isLoading).toBe(false);
      let complete!: (runs: Run[]) => void;
      if (mode !== "unconfirmed") {
        clientMockState.listRuns.mockImplementationOnce(
          () =>
            new Promise<Run[]>((resolve) => {
              complete = resolve;
            }),
        );
        await act(async () => {
          await rs.advanceTimersByTimeAsync(2100);
        });
      }
      await act(async () =>
        result.current.sendMessage("thread-1", { text: "new turn", files: [] }),
      );
      await flushFrames();
      expect(signal.aborted).toBe(false);
      if (mode !== "unconfirmed") {
        const ended = { ...ACTIVE_RUN, status: "success" } as Run;
        clientMockState.listRuns.mockResolvedValue(
          mode === "ended"
            ? [ended]
            : [{ ...ACTIVE_RUN, run_id: "other" }, ended],
        );
        activeInput = "other";
        act(() => complete([ended]));
        await flushFrames();
        if (withInputs) expect(confirmed).toBe(true);
        expect(result.current.tokenUsageRun.settledRunId).toBeUndefined();
        expect(result.current.canSendInput).toBe(false);
        expect(result.current.tokenUsageRun.active).toBe(true);
      }
      if (mode === "another pointer")
        window.sessionStorage.setItem("lg:stream:thread-1", "other");
      await act(async () => result.current.thread.stop());
      expect(signal.aborted).toBe(true);
      expect(clientMockState.cancel).not.toHaveBeenCalled();
      if (mode === "another pointer")
        expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe(
          "other",
        );
      if (mode !== "unconfirmed") return;
      const before = clientMockState.listRuns.mock.calls.length;
      await act(async () => {
        await rs.advanceTimersByTimeAsync(4100);
      });
      expect(clientMockState.listRuns.mock.calls.length).toBeGreaterThan(
        before,
      );
    } finally {
      unmount();
    }
  },
);

test.each([
  "reject",
  "late rejection",
  "stop",
  "successor",
  "reject without prior ID",
  "two anonymous finishes",
])(
  "a pending submission preserves the previous usage deadline until admission (%s)",
  async (mode) => {
    clientMockState.listRuns.mockResolvedValue([]);
    const original = fetch;
    let total = 90;
    const reads: boolean[] = [];
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = input instanceof Request ? input.url : String(input);
        if (!url.includes("/token-usage")) return original(input, init);
        reads.push(url.includes("include_active=true"));
        return Response.json({ thread_id: "thread-1", total_tokens: total });
      },
    );
    clientMockState.getHistory.mockResolvedValue([
      { values: { messages: [], title: "Saved" } },
    ]);
    const anonymous =
      mode === "reject without prior ID" || mode === "two anonymous finishes";
    type Options = {
      signal: AbortSignal;
      onRunCreated: (meta: { thread_id: string; run_id: string }) => void;
    };
    let respond!: () => void;
    clientMockState.stream
      .mockImplementationOnce(async function* (
        _thread,
        _agent,
        options: Options,
      ) {
        if (!anonymous)
          options.onRunCreated({ thread_id: "thread-1", run_id: "first" });
        yield { event: "values", data: { messages: [] } };
        yield { event: "end", data: null };
      })
      .mockImplementationOnce(async function* (
        _thread,
        _agent,
        options: Options,
      ) {
        await new Promise<void>((resolve, reject) => {
          respond = resolve;
          options.signal.addEventListener("abort", () =>
            reject(new DOMException("stopped", "AbortError")),
          );
        });
        if (mode === "two anonymous finishes") {
          yield { event: "values", data: { messages: [] } };
          yield { event: "end", data: null };
          return;
        }
        if (mode !== "successor")
          throw Object.assign(new Error("conflict"), { status: 409 });
        options.onRunCreated({ thread_id: "thread-1", run_id: "second" });
        yield { event: "values", data: { messages: [] } };
        await new Promise<void>(() => undefined);
      });
    const { result, unmount, queryClient } = renderThread();
    const send = async (text: string) => {
      await act(async () =>
        result.current.sendMessage("thread-1", { text, files: [] }),
      );
      await flushFrames();
    };
    const advance = async (ms: number) => {
      await act(async () => {
        await rs.advanceTimersByTimeAsync(ms);
      });
      await flushFrames();
    };
    try {
      await flushFrames();
      await send("first");
      const first = result.current.tokenUsageRun.settledRunId;
      expect(first).toBeDefined();
      if (!anonymous) expect(first).toBe("first");
      expect(result.current.usage.headerUsage?.totalTokens).toBe(90);
      reads.length = 0;
      await advance(500);
      await send("second");
      expect(reads).toEqual([true]);
      if (mode === "late rejection") {
        total = 176;
        await advance(2600);
        expect(reads).toEqual([true]);
      }
      if (mode === "stop") {
        await act(async () => result.current.thread.stop());
        expect(clientMockState.cancel).not.toHaveBeenCalled();
      } else act(respond);
      await flushFrames();
      if (mode === "successor") {
        expect(result.current.tokenUsageRun.activeRunId).toBe("second");
        await advance(2600);
        expect(reads).toEqual([true]);
        return;
      }
      if (mode === "two anonymous finishes") {
        expect(result.current.tokenUsageRun.settledRunId).toBeDefined();
        expect(result.current.tokenUsageRun.settledRunId).not.toBe(first);
        await advance(2999);
        expect(reads).toEqual([true, false]);
        total = 176;
        await advance(2);
        expect(reads).toEqual([true, false, false]);
        expect(result.current.usage.headerUsage?.totalTokens).toBe(176);
        return;
      }
      expect(result.current.tokenUsageRun.settledRunId).toBe(first);
      expect(reads).toEqual([true, false]);
      if (mode !== "late rejection") {
        await advance(2499);
        expect(reads).toEqual([true, false]);
        total = 176;
        await advance(2);
        expect(reads).toEqual([true, false, false]);
      }
      expect(result.current.usage.headerUsage?.totalTokens).toBe(176);
      const count = reads.length;
      await advance(5000);
      expect(reads).toHaveLength(count);
      expect(clientMockState.stream).toHaveBeenCalledTimes(2);
    } finally {
      unmount();
      queryClient.clear();
    }
  },
);

test("restores an initial usage read after a rejected POST without metadata", async () => {
  clientMockState.listRuns.mockResolvedValue([]);
  const original = fetch;
  const reads: boolean[] = [];
  rs.stubGlobal(
    "fetch",
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = input instanceof Request ? input.url : String(input);
      if (!url.includes("/token-usage")) return original(input, init);
      reads.push(url.includes("include_active=true"));
      if (reads.length < 3) return new Promise<Response>(() => undefined);
      return Response.json({ thread_id: "thread-1", total_tokens: 160 });
    },
  );
  let reject!: () => void;
  clientMockState.stream.mockImplementationOnce(async function* () {
    await new Promise<void>((_, fail) => {
      reject = () =>
        fail(Object.assign(new Error("conflict"), { status: 409 }));
    });
    yield { event: "values", data: {} };
  });
  const { result, unmount } = renderThread();
  try {
    await flushFrames();
    await act(async () =>
      result.current.sendMessage("thread-1", { text: "retry", files: [] }),
    );
    await flushFrames();
    expect(reads).toEqual([false, true]);
    act(reject);
    await flushFrames();
    await act(async () => {
      await rs.advanceTimersByTimeAsync(5000);
    });
    expect(reads).toEqual([false, true, false]);
    expect(result.current.usage.data?.total_tokens).toBe(160);
  } finally {
    unmount();
  }
});

test("a native reconnect can resume and settle entirely by run ID", async () => {
  window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
  clientMockState.listRuns.mockResolvedValue([]);
  const run = { ...ACTIVE_RUN, thread_id: "thread-1" };
  clientMockState.getRun.mockResolvedValue(run);
  clientMockState.joinStream.mockImplementationOnce(async function* () {
    yield { event: "values", data: { messages: [] } };
    throw new Error("disconnected");
  });
  clientMockState.joinStream.mockImplementationOnce(async function* () {
    yield {
      event: "custom",
      data: new RunStreamUnavailable("thread-1", "run-active"),
    };
  });
  const { result, unmount } = renderThread();
  try {
    await flushFrames();
    expect(result.current.tokenUsageRun.activeRunId).toBe("run-active");
    expect(clientMockState.joinStream).toHaveBeenCalledTimes(2);
    clientMockState.getRun.mockResolvedValue({ ...run, status: "interrupted" });
    await act(async () => {
      await rs.advanceTimersByTimeAsync(2100);
    });
    await flushFrames();
    expect(result.current.tokenUsageRun.settledRunId).toBe("run-active");
    expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBeNull();
    const reads = clientMockState.getRun.mock.calls.length;
    await act(async () => {
      await rs.advanceTimersByTimeAsync(20000);
    });
    expect(clientMockState.getRun).toHaveBeenCalledTimes(reads);
  } finally {
    unmount();
  }
});

test("releases a silent retired SDK stream before joining the successor without cancelling either run", async () => {
  window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
  let reader!: AbortSignal;
  clientMockState.joinStream.mockImplementation(async function* (
    _thread,
    _id,
    options: { signal: AbortSignal },
  ) {
    reader = options.signal;
    yield { event: "values", data: { messages: [] } };
    await new Promise<void>((_, reject) =>
      options.signal.addEventListener("abort", () =>
        reject(new DOMException("AbortError: reader stopped", "AbortError")),
      ),
    );
  });
  const { result, unmount, queryClient } = renderThread();
  try {
    await flushFrames();
    const previous = reader;
    clientMockState.listRuns.mockResolvedValue([
      { ...ACTIVE_RUN, run_id: "next" },
    ]);
    clientMockState.getRun.mockResolvedValue({
      ...ACTIVE_RUN,
      thread_id: "thread-1",
      status: "success",
    });
    await act(async () => {
      await queryClient.invalidateQueries({
        queryKey: ["thread", "thread-1"],
        exact: true,
      });
    });
    await flushFrames();
    expect(previous.aborted).toBe(false);
    await act(async () => {
      await rs.advanceTimersByTimeAsync(46000);
    });
    await flushFrames();
    expect(previous.aborted).toBe(true);
    expect(clientMockState.cancel).not.toHaveBeenCalled();
    expect(
      clientMockState.joinStream.mock.calls.map((call) => call[1]),
    ).toEqual(["run-active", "next"]);
    expect(result.current.activeRunId).toBe("next");
    expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe("next");
  } finally {
    unmount();
  }
});

test.each([
  "terminal preflight",
  "retired during state read",
  "open after end",
  "open after end without AbortSignal.any",
])(
  "a stalled SDK history read releases the stream queue after %s",
  async (mode) => {
    const completed = new Set<string>();
    const sdk = getAPIClient(true, completed);
    window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    const original = fetch;
    let historySignal: AbortSignal | undefined;
    let streamSignal: AbortSignal | undefined;
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = input instanceof Request ? input.url : String(input);
        if (url.endsWith("/runs/run-active"))
          return Response.json(
            mode === "terminal preflight"
              ? { ...ACTIVE_RUN, status: "success" }
              : {
                  ...ACTIVE_RUN,
                  kwargs: { input: { messages: [{ id: "input" }] } },
                },
          );
        if (url.endsWith("/threads/thread-1/state")) {
          if (mode === "retired during state read") completed.add("run-active");
          return Response.json({ values: { messages: [] } });
        }
        if (url.includes("/runs/run-active/stream")) {
          streamSignal = init?.signal ?? undefined;
          return new Response(
            new ReadableStream({
              start(controller) {
                controller.enqueue(
                  new TextEncoder().encode("event: end\ndata: null\n\n"),
                );
              },
            }),
            { headers: { "Content-Type": "text/event-stream" } },
          );
        }
        if (!url.endsWith("/threads/thread-1/history"))
          return original(input, init);
        if (!historySignal && !clientMockState.joinStream.mock.calls.length)
          return Response.json([{ values: { messages: [], title: "Saved" } }]);
        historySignal = init?.signal ?? undefined;
        return new Promise<Response>((_, reject) =>
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("history stopped", "AbortError")),
          ),
        );
      },
    );
    clientMockState.getHistory.mockImplementation(() =>
      sdk.threads.getHistory("thread-1", { limit: 1 }),
    );
    clientMockState.joinStream.mockImplementationOnce(
      sdk.runs.joinStream.bind(sdk.runs),
    );
    clientMockState.joinStream.mockImplementationOnce(async function* () {
      yield { event: "values", data: { messages: [] } };
      await new Promise<void>(() => undefined);
    });
    const any = Object.getOwnPropertyDescriptor(AbortSignal, "any");
    if (mode.endsWith("without AbortSignal.any"))
      Reflect.deleteProperty(AbortSignal, "any");
    const { unmount, queryClient, result } = renderThread();
    try {
      await flushFrames();
      clientMockState.listRuns.mockResolvedValue([
        { ...ACTIVE_RUN, run_id: "next" },
        { ...ACTIVE_RUN, status: "success" },
      ]);
      await act(async () => {
        await queryClient.invalidateQueries({
          queryKey: ["thread", "thread-1"],
          exact: true,
        });
      });
      await flushFrames();
      expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
      await act(async () => {
        await rs.advanceTimersByTimeAsync(46000);
      });
      await flushFrames();
      expect(
        clientMockState.joinStream.mock.calls.map((call) => call[1]),
      ).toEqual(["run-active", "next"]);
      expect(historySignal?.aborted).toBe(true);
      if (mode.startsWith("open after end"))
        expect(streamSignal?.aborted).toBe(true);
      expect(result.current.thread.isLoading).toBe(true);
      expect(result.current.thread.error).toBeUndefined();
      expect(clientMockState.cancel).not.toHaveBeenCalled();
      await act(async () => result.current.thread.stop());
      expect(clientMockState.cancel).toHaveBeenCalledWith("thread-1", "next");
    } finally {
      if (any) Object.defineProperty(AbortSignal, "any", any);
      unmount();
    }
  },
);

test.each([false, true])(
  "a successor keeps Stop after the previous history read (failed=%s)",
  async (fail) => {
    window.sessionStorage.setItem("lg:stream:thread-1", "run-active");
    const finished = { ...ACTIVE_RUN, status: "success" } as Run;
    const next = { ...ACTIVE_RUN, run_id: "next" } as Run;
    clientMockState.getHistory.mockResolvedValueOnce([]);
    if (fail)
      clientMockState.getHistory.mockRejectedValueOnce(
        Object.assign(new Error("history read failed"), { status: 503 }),
      );
    clientMockState.joinStream
      .mockImplementationOnce(async function* () {
        clientMockState.listRuns.mockResolvedValue([finished]);
        yield {
          event: "custom",
          data: new RunStreamEnded("thread-1", "run-active"),
        };
        yield { event: "end", data: null };
      })
      .mockImplementationOnce(async function* () {
        yield { event: "values", data: { messages: [] } };
        await new Promise<void>(() => undefined);
      });
    const { result, unmount, queryClient } = renderThread();
    try {
      await flushFrames();
      clientMockState.listRuns.mockResolvedValue([next, finished]);
      await act(async () => {
        await queryClient.invalidateQueries({
          queryKey: ["thread", "thread-1"],
          exact: true,
        });
      });
      await flushFrames();
      const { thread, activeRunId } = result.current;
      expect(activeRunId).toBe("next");
      expect(
        clientMockState.joinStream.mock.calls.map((call) => call[1]),
      ).toEqual(["run-active", "next"]);
      if (fail) expect(thread.error).toMatchObject({ status: 503 });
      const status = getChatInputStatus(thread);
      expect(getInputSubmitAction({ text: "", fileCount: 0, status })).toEqual({
        kind: "stop",
      });
      await act(async () => {
        await thread.stop();
      });
      expect(clientMockState.cancel.mock.calls).toEqual([["thread-1", "next"]]);
    } finally {
      unmount();
      queryClient.clear();
    }
  },
);

test.each([false, true, "reopen", "already open"])(
  "a run admitted just before unmount starts only in its mounted view (leave=%s)",
  async (leave) => {
    clientMockState.useAdapter = true;
    clientMockState.listRuns.mockResolvedValue([]);
    const original = fetch;
    let release!: () => void;
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = input instanceof Request ? input.url : String(input);
        if (path.endsWith("/runs/admitted"))
          return Response.json({
            ...ACTIVE_RUN,
            thread_id: "thread-1",
            run_id: "admitted",
          });
        if (path.includes("/runs/admitted/stream"))
          return new Response(
            new ReadableStream({
              start(controller) {
                init?.signal?.addEventListener(
                  "abort",
                  () => controller.close(),
                  { once: true },
                );
              },
            }),
            { headers: { "Content-Type": "text/event-stream" } },
          );
        if (!path.endsWith("/runs/stream")) return original(input, init);
        return new Promise<Response>((resolve, reject) => {
          init?.signal?.addEventListener(
            "abort",
            () => reject(new DOMException("Aborted", "AbortError")),
            { once: true },
          );
          release = () =>
            resolve(
              new Response("event: end\ndata: null\n\n", {
                headers: {
                  "Content-Type": "text/event-stream",
                  "Content-Location": "/threads/thread-1/runs/admitted",
                },
              }),
            );
        });
      },
    );
    const onStart = rs.fn();
    const queryClient = new QueryClient();
    const { result, unmount } = renderHook(
      () =>
        useThreadStream({
          threadId: "thread-1",
          context: DEFAULT_LOCAL_SETTINGS.context,
          onStart,
        }),
      { wrapper: createWrapper(queryClient) },
    );
    await flushFrames();
    await act(async () =>
      result.current.sendMessage("thread-1", { text: "send", files: [] }),
    );
    await flushFrames();
    let immediate: ReturnType<typeof renderThread> | undefined;
    act(() => {
      release();
      if (leave) {
        unmount();
        if (leave === "already open") immediate = renderThread();
        if (leave === true)
          window.sessionStorage.setItem("lg:stream:thread-1", "successor");
      }
    });
    await flushFrames();
    expect(onStart.mock.calls).toEqual(leave ? [] : [["thread-1", "admitted"]]);
    expect(clientMockState.cancel).not.toHaveBeenCalled();
    if (leave === true)
      expect(window.sessionStorage.getItem("lg:stream:thread-1")).toBe(
        "successor",
      );
    if (leave === "reopen" || leave === "already open") {
      // The first list on return may still omit the just-admitted run.
      const reopened = immediate ?? renderThread();
      await flushFrames();
      expect(reopened.result.current.tokenUsageRun.activeRunId).toBe(
        "admitted",
      );
      await act(async () => reopened.result.current.thread.stop());
      expect(clientMockState.cancel.mock.calls).toEqual([
        ["thread-1", "admitted"],
      ]);
      reopened.unmount();
      reopened.queryClient.clear();
    }
    if (!leave) unmount();
    queryClient.clear();
  },
);

test("unmount before a queued send cannot deliver previous history as a finish", async () => {
  clientMockState.useAdapter = true;
  clientMockState.listRuns.mockResolvedValue([]);
  clientMockState.getHistory.mockResolvedValue([
    {
      values: {
        messages: [{ type: "ai", id: "previous", content: "old answer" }],
      },
      next: [],
      tasks: [],
      metadata: {},
      checkpoint: {
        thread_id: "thread-1",
        checkpoint_ns: "",
        checkpoint_id: "prior",
      },
      parent_checkpoint: null,
    },
  ]);
  const onFinish = rs.fn();
  const { result, unmount, queryClient } = renderThread(onFinish);
  await flushFrames();
  const prior = clientMockState.getHistory.mock.calls.length;
  expect(prior).toBeGreaterThan(0);
  await act(async () => {
    const sending = result.current.sendMessage("thread-1", {
      text: "leaving",
      files: [],
    });
    unmount();
    await sending;
  });
  await flushFrames();
  expect(onFinish).not.toHaveBeenCalled();
  expect(clientMockState.getHistory).toHaveBeenCalledTimes(prior);
  expect(clientMockState.cancel).not.toHaveBeenCalled();
  queryClient.clear();
});

test("unmount during thread creation prevents a late run submission", async () => {
  let release!: () => void;
  const onStart = rs.fn();
  const queryClient = new QueryClient();
  clientMockState.createThread.mockClear().mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        release = () => resolve({ thread_id: "leaving" });
      }),
  );
  const { result, unmount } = renderHook(
    () =>
      useThreadStream({
        displayThreadId: "leaving",
        context: DEFAULT_LOCAL_SETTINGS.context,
        onStart,
      }),
    { wrapper: createWrapper(queryClient) },
  );
  await act(async () =>
    result.current.sendMessage("leaving", { text: "draft", files: [] }),
  );
  await flushFrames();
  expect(clientMockState.createThread).toHaveBeenCalledTimes(1);
  const signal = clientMockState.createThread.mock.calls[0]?.[0].signal;
  unmount();
  release();
  await flushFrames();
  expect(clientMockState.stream).not.toHaveBeenCalled();
  expect(onStart).not.toHaveBeenCalled();
  expect(signal?.aborted).toBe(true);
  expect(clientMockState.cancel).not.toHaveBeenCalled();
  queryClient.clear();
});

test.each([
  404,
  503,
  "pending",
  "uncached",
  "stale cache",
  "listed before EOF",
  "delayed old",
  "retry",
  "repeated errors",
  "list failure",
  "list omission",
  "outage",
  "stalled",
])(
  "an unavailable stream yields to a fresh run with %s detail",
  async (status) => {
    window.sessionStorage.setItem("lg:stream:thread-1", "gone");
    const previous = {
      ...ACTIVE_RUN,
      thread_id: "thread-1",
      run_id: "gone",
      created_at: "2026-11-27T00:01:00.000500Z",
    };
    const older = {
      ...previous,
      run_id: "older",
      created_at: "2026-11-27T00:01:00.000100Z",
    };
    const next = {
      ...previous,
      run_id: "run-active",
      created_at: "2026-11-27T00:01:00.000900Z",
    };
    // The old ID may have no timestamp, or one from just the list or preflight.
    const initial =
      status === "listed before EOF" ||
      status === "list failure" ||
      status === "list omission"
        ? [next]
        : status === "stale cache"
          ? [older]
          : typeof status === "number"
            ? [previous]
            : [];
    clientMockState.listRuns.mockResolvedValue(initial);
    const original = fetch;
    rs.stubGlobal(
      "fetch",
      async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = input instanceof Request ? input.url : String(input);
        if (path.endsWith("/runs/gone"))
          return status === "pending"
            ? Response.json(previous)
            : Response.json({}, { status: 404 });
        if (path.includes("/runs/gone/stream"))
          return new Response('event: values\ndata: {"messages":[]}\n\n', {
            headers: { "Content-Type": "text/event-stream" },
          });
        return original(input, init);
      },
    );
    const runs = getAPIClient(true, new Set()).runs;
    clientMockState.joinStream.mockImplementationOnce(
      runs.joinStream.bind(runs),
    );
    clientMockState.joinStream.mockImplementationOnce(async function* () {
      yield { event: "values", data: { messages: [] } };
      await new Promise<void>(() => undefined);
    });
    let resolveDetail!: (run: Run) => void;
    if (
      status === "pending" ||
      status === "delayed old" ||
      status === "retry" ||
      status === "repeated errors" ||
      status === "stalled"
    ) {
      const detail = new Promise<Run>((resolve) => {
        resolveDetail = resolve;
      });
      let failures =
        status === "retry" ? 1 : status === "repeated errors" ? 2 : 0;
      clientMockState.getRun.mockImplementation(async (_thread, id) => {
        if (id === next.run_id) return next;
        if (id !== previous.run_id || failures-- > 0)
          throw Object.assign(new Error("offline"), { status: 503 });
        return detail;
      });
    } else
      clientMockState.getRun.mockImplementation(async (_thread, id) => {
        if (id === next.run_id) return next;
        throw Object.assign(new Error("unavailable"), {
          status:
            typeof status === "number"
              ? status
              : status === "list failure"
                ? 404
                : 503,
        });
      });
    const { result, unmount, queryClient } = renderThread(undefined, initial);
    try {
      await flushFrames();
      const expectBlocked = async () => {
        const onSent = rs.fn();
        await act(async () =>
          result.current.sendMessage(
            "thread-1",
            { text: "keep draft", files: [] },
            undefined,
            { onSent },
          ),
        );
        expect(onSent).not.toHaveBeenCalled();
        expect(result.current.isResolvingRun).toBe(true);
        expect(clientMockState.stream).not.toHaveBeenCalled();
        expect(clientMockState.joinStream).toHaveBeenCalledTimes(1);
      };
      const refresh = async () => {
        await act(async () => {
          await queryClient.invalidateQueries({
            queryKey: ["thread", "thread-1"],
            exact: true,
          });
        });
        await flushFrames();
      };
      if (
        status === "listed before EOF" ||
        status === "list failure" ||
        status === "list omission"
      ) {
        await expectBlocked();
        if (status === "list omission") {
          clientMockState.listRuns.mockResolvedValueOnce([]);
          await refresh();
          expect(queryClient.getQueryData(["thread", "thread-1"])).toEqual([]);
          await expectBlocked();
        }
        if (status === "list failure") {
          clientMockState.listRuns.mockRejectedValueOnce(new Error("offline"));
          await refresh();
          expect(
            queryClient.getQueryState(["thread", "thread-1"])?.status,
          ).toBe("error");
          await expectBlocked();
        }
      } else if (status !== "retry" && status !== "repeated errors") {
        clientMockState.listRuns.mockResolvedValue([]);
        await act(async () => {
          await rs.advanceTimersByTimeAsync(2200);
        });
        await flushFrames();
        expect(result.current.tokenUsageRun.awaitingStatus).toBe(true);
        expect(result.current.tokenUsageRun.settledRunId).toBeUndefined();
        clientMockState.listRuns.mockResolvedValue(
          status === "uncached" ? [] : [older],
        );
        await refresh();
        if (status !== "uncached") await expectBlocked();
      }
      if (
        status === "delayed old" ||
        status === "retry" ||
        status === "repeated errors"
      ) {
        if (status !== "delayed old") {
          clientMockState.listRuns.mockResolvedValue([older]);
          await refresh();
        }
        await refresh();
        await expectBlocked();
        resolveDetail(previous);
        await flushFrames();
        expect(result.current.activeRunId).toBe("gone");
        await act(async () => result.current.thread.stop());
        expect(clientMockState.cancel.mock.calls).toEqual([
          ["thread-1", "gone"],
        ]);
        return;
      }
      if (status === "outage") {
        await act(async () => {
          await rs.advanceTimersByTimeAsync(50000);
        });
        await flushFrames();
        await expectBlocked();
        clientMockState.getRun.mockImplementation(async (_thread, id) =>
          id === previous.run_id ? previous : { ...older, status: "success" },
        );
        await act(async () => {
          await queryClient.invalidateQueries({
            queryKey: ["observed-run", "thread-1"],
          });
        });
        await flushFrames();
        expect(result.current.activeRunId).toBe("gone");
        await act(async () => result.current.thread.stop());
        expect(clientMockState.cancel.mock.calls).toEqual([
          ["thread-1", "gone"],
        ]);
        return;
      }
      clientMockState.listRuns.mockResolvedValue([next]);
      await act(async () => {
        await rs.advanceTimersByTimeAsync(4500);
      });
      await flushFrames();
      const waitForDeadline = status === "stalled";
      if (waitForDeadline) await expectBlocked();
      await act(async () => {
        await rs.advanceTimersByTimeAsync(waitForDeadline ? 46000 : 8000);
      });
      await flushFrames();
      expect(result.current.tokenUsageRun.activeRunId).toBe("run-active");
      expect(result.current.isResolvingRun).toBe(false);
      expect(
        clientMockState.joinStream.mock.calls.map((call) => call[1]),
      ).toEqual(["gone", "run-active"]);
      await act(async () => result.current.thread.stop());
      expect(clientMockState.cancel.mock.calls).toEqual([
        ["thread-1", "run-active"],
      ]);
    } finally {
      unmount();
    }
  },
);

test("a missing native reconnect yields to a fresh active run", async () => {
  window.sessionStorage.setItem("lg:stream:thread-1", "gone");
  clientMockState.getRun.mockImplementation(
    () => new Promise<Run>(() => undefined),
  );
  clientMockState.joinStream.mockImplementationOnce(async function* () {
    throw Object.assign(new Error("missing"), { status: 404 });
  });
  clientMockState.joinStream.mockImplementationOnce(async function* () {
    yield { event: "values", data: { messages: [] } };
    await new Promise<void>(() => undefined);
  });
  const { result, unmount } = renderThread();
  try {
    await flushFrames();
    await act(async () => {
      await rs.advanceTimersByTimeAsync(6100);
    });
    await flushFrames();
    expect(
      clientMockState.joinStream.mock.calls.map((call) => call[1]),
    ).toEqual(["gone", "run-active"]);
    expect(result.current.activeRunId).toBe("run-active");
    await act(async () => result.current.thread.stop());
    expect(clientMockState.cancel).toHaveBeenCalledWith(
      "thread-1",
      "run-active",
    );
  } finally {
    unmount();
  }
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
        activeRunId: "run-active",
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
