import type { Message } from "@langchain/langgraph-sdk";
import { afterEach, expect, test, rs } from "@rstest/core";

import {
  clearReconnectRun,
  getAPIClient,
  isInactiveRunStreamError,
  isRunNotCancellableError,
  StreamReplayGapError,
} from "@/core/api/api-client";
import { getMessageGroups } from "@/core/messages/utils";
import { withRecoveredInputSeq } from "@/core/threads/message-order";

function makeSessionStorage() {
  const values = new Map<string, string>();
  return {
    getItem: rs.fn((key: string) => values.get(key) ?? null),
    removeItem: rs.fn((key: string) => {
      values.delete(key);
    }),
    setItem: rs.fn((key: string, value: string) => {
      values.set(key, value);
    }),
  };
}

function makeSSEResponse(body: string, headers?: HeadersInit) {
  return new Response(body, {
    status: 200,
    headers: {
      "Content-Type": "text/event-stream",
      ...headers,
    },
  });
}

afterEach(() => {
  rs.unstubAllGlobals();
});

test("Bot transport only joins its assigned Run, without Gateway credentials", async () => {
  const fetchFn = rs.fn(async () =>
    makeSSEResponse("event: end\ndata: null\n\n"),
  );
  rs.stubGlobal("fetch", fetchFn);
  const scope = {
    kind: "bot",
    apiUrl: "http://127.0.0.1:8787",
    bot: "one",
    route: "desk-1",
    seq: 1,
    runId: "run-1",
  } as const;
  const client = getAPIClient(scope);
  expect(client).not.toBe(getAPIClient({ ...scope, route: "desk-2" }));
  expect(client).not.toBe(getAPIClient(false));
  expect(getAPIClient({ kind: "classic" })).toBe(getAPIClient(false));
  await expect(
    client.runs.joinStream("bot-one", "other").next(),
  ).rejects.toThrow();
  await expect(
    client.runs.joinStream("bot-two", "run-1").next(),
  ).rejects.toThrow();
  await expect(client.runs.cancel("bot-one", "run-1")).rejects.toThrow();
  await expect(client.threads.create()).rejects.toThrow();
  await expect(
    getAPIClient({ ...scope, apiUrl: "https://example.org" })
      .runs.joinStream("bot-one", "run-1")
      .next(),
  ).rejects.toThrow();
  expect(fetchFn).not.toHaveBeenCalled();
  const signal = new AbortController().signal;
  await client.runs.joinStream("bot-one", "run-1", { signal }).next();
  expect(fetchFn).toHaveBeenCalledTimes(1);
  expect(fetchFn).toHaveBeenCalledWith(scope.apiUrl + "/stream", {
    method: "POST",
    credentials: "omit",
    redirect: "error",
    referrerPolicy: "no-referrer",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      bot: "one",
      route: "desk-1",
      seq: 1,
      run_id: "run-1",
    }),
    signal,
  });
});

test("identifies inactive run stream errors", () => {
  const error = Object.assign(
    new Error(
      'HTTP 409: {"detail":"Run run-1 is not active on this worker and cannot be streamed"}',
    ),
    { status: 409 },
  );

  expect(isInactiveRunStreamError(error)).toBe(true);
});

test("does not classify unrelated conflict errors as inactive streams", () => {
  const error = Object.assign(new Error("HTTP 409: run is still active"), {
    status: 409,
  });

  expect(isInactiveRunStreamError(error)).toBe(false);
});

test("clears matching reconnect metadata", () => {
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:thread-1", "run-1");
  rs.stubGlobal("window", { sessionStorage });

  clearReconnectRun("thread-1", "run-1");

  expect(sessionStorage.removeItem).toHaveBeenCalledWith("lg:stream:thread-1");
});

test("keeps newer reconnect metadata", () => {
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:thread-1", "newer-run");
  rs.stubGlobal("window", { sessionStorage });

  clearReconnectRun("thread-1", "stale-run");

  expect(sessionStorage.removeItem).not.toHaveBeenCalled();
});

test("ignores reconnect metadata storage access failures", () => {
  rs.stubGlobal("window", {
    get sessionStorage() {
      throw new DOMException("Blocked", "SecurityError");
    },
  });

  expect(() => clearReconnectRun("thread-1", "run-1")).not.toThrow();
});

test.each(["http", "network"])(
  "does not retry run creation after an ambiguous %s failure",
  async (failure) => {
    const sessionStorage = makeSessionStorage();
    let attempts = 0;
    const fetchFn = rs.fn(async () => {
      attempts += 1;
      if (failure === "network") {
        throw new TypeError("connection interrupted");
      }
      const status = attempts === 1 ? 504 : 400;
      return new Response(JSON.stringify({ detail: "request failed" }), {
        status,
      });
    });
    rs.stubGlobal("window", {
      location: { origin: "http://localhost:2026" },
      sessionStorage,
    });
    rs.stubGlobal("fetch", fetchFn);

    const consume = async () => {
      for await (const entry of getAPIClient(true).runs.stream(
        "thread-no-retry",
        "lead_agent",
        { input: { messages: [] } },
      )) {
        void entry;
      }
    };

    await expect(consume()).rejects.toThrow(
      failure === "http" ? "HTTP 504" : "connection interrupted",
    );
    expect(fetchFn).toHaveBeenCalledTimes(1);
  },
);

test.each([0, 1, 4, 5])(
  "preserves the recovery GET retry budget without recreating the run (%s failures)",
  async (recoveryFailures) => {
    const sessionStorage = makeSessionStorage();
    const encoder = new TextEncoder();
    let interruptStream: (() => void) | undefined;
    const interruptedBody = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode(
            'id: 1-0\nevent: custom\ndata: {"phase":"started"}\n\n',
          ),
        );
        interruptStream = () => {
          controller.error(new TypeError("connection interrupted"));
        };
      },
    });
    const requests: Array<{
      url: string;
      method: string | undefined;
      lastEventId: string | null;
    }> = [];
    const fetchFn = rs.fn(async (_url: string | URL, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      requests.push({
        url: String(_url),
        method: init?.method,
        lastEventId: headers.get("Last-Event-ID"),
      });
      if (requests.length === 1) {
        return new Response(interruptedBody, {
          status: 200,
          headers: {
            "Content-Type": "text/event-stream",
            "Content-Location": "/threads/thread-reconnect/runs/run-reconnect",
            Location:
              "/threads/thread-reconnect/runs/run-reconnect/stream?stream_mode=custom",
          },
        });
      }
      if (requests.length <= recoveryFailures + 1) {
        return new Response(JSON.stringify({ detail: "gateway timeout" }), {
          status: 504,
        });
      }
      return makeSSEResponse("id: 2-0\nevent: end\ndata: null\n\n");
    });
    rs.stubGlobal("window", {
      location: { origin: "http://localhost:2026" },
      sessionStorage,
    });
    rs.stubGlobal("fetch", fetchFn);
    rs.stubGlobal("setTimeout", (callback: () => void) => {
      callback();
      return 0;
    });

    const received: Array<{ id?: string; event: string; data: unknown }> = [];
    const consume = async () => {
      for await (const entry of getAPIClient(true).runs.stream(
        "thread-reconnect",
        "lead_agent",
        { input: { messages: [] } },
      )) {
        received.push(entry);
        if ("id" in entry && entry.id === "1-0") {
          interruptStream?.();
        }
      }
    };
    // The SDK retries four times after the initial HTTP attempt. Exhaustion
    // must surface the error instead of starting a new run or retrying forever.
    if (recoveryFailures === 5) {
      await expect(consume()).rejects.toThrow("HTTP 504");
    } else {
      await consume();
    }

    expect(received).toEqual([
      { id: "1-0", event: "custom", data: { phase: "started" } },
      ...(recoveryFailures === 5
        ? []
        : [{ id: "2-0", event: "end", data: null }]),
    ]);
    expect(requests).toEqual([
      {
        url: "http://localhost:2026/mock/api/threads/thread-reconnect/runs/stream",
        method: "POST",
        lastEventId: null,
      },
      ...Array.from({ length: Math.min(recoveryFailures + 1, 5) }, () => ({
        url: "http://localhost:2026/mock/api/threads/thread-reconnect/runs/run-reconnect/stream?stream_mode=custom",
        method: "GET",
        lastEventId: "1-0",
      })),
    ]);
  },
);

test("keeps retries for reads and explicit stream joins", async () => {
  const attempts = new Map<string, number>();
  const fetchFn = rs.fn(async (url: string | URL) => {
    const path = new URL(url).pathname;
    const attempt = (attempts.get(path) ?? 0) + 1;
    attempts.set(path, attempt);
    if (attempt === 1) {
      return new Response("gateway timeout", { status: 504 });
    }
    return path.endsWith("/stream")
      ? makeSSEResponse("event: end\ndata: null\n\n")
      : Response.json({ status: "running" });
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage: makeSessionStorage(),
  });
  rs.stubGlobal("fetch", fetchFn);
  rs.stubGlobal("setTimeout", (callback: () => void) => {
    callback();
    return 0;
  });

  const received: Array<{ event: string; data: unknown }> = [];
  for await (const entry of getAPIClient(true).runs.joinStream(
    "thread-read-retry",
    "run-read-retry",
  )) {
    received.push(entry);
  }

  expect(received).toEqual([{ event: "end", data: null }]);
  expect([...attempts.entries()]).toEqual([
    ["/mock/api/threads/thread-read-retry/runs/run-read-retry", 2],
    ["/mock/api/threads/thread-read-retry/runs/run-read-retry/stream", 2],
  ]);
});

test("clears stale reconnect metadata when join stream cannot be resumed", async () => {
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:thread-1", "run-1");
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal(
    "fetch",
    rs.fn(async () => {
      return new Response(
        JSON.stringify({
          detail:
            "Run run-1 is not active on this worker and cannot be streamed",
        }),
        { status: 409 },
      );
    }),
  );

  await expect(
    getAPIClient(true).runs.joinStream("thread-1", "run-1").next(),
  ).resolves.toMatchObject({ done: true });

  expect(sessionStorage.removeItem).toHaveBeenCalledWith("lg:stream:thread-1");
});

test("rethrows unrelated streaming errors", async () => {
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:thread-1", "run-1");
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal(
    "fetch",
    rs.fn(async () => {
      return new Response(JSON.stringify({ detail: "run is still active" }), {
        status: 409,
      });
    }),
  );

  await expect(
    getAPIClient(true).runs.joinStream("thread-1", "run-1").next(),
  ).rejects.toThrow("HTTP 409");

  expect(sessionStorage.removeItem).not.toHaveBeenCalled();
});

test("identifies terminal-state cancel conflicts", () => {
  const error = Object.assign(
    new Error(
      'HTTP 409: {"detail":"Run run-1 is not cancellable (status: success)"}',
    ),
    { status: 409 },
  );

  expect(isRunNotCancellableError(error)).toBe(true);
});

test("does not classify not-active-on-worker cancel as terminal", () => {
  // A run still pending/running on another worker is a real cancel failure —
  // it must stay visible and must NOT be swallowed.
  const error = Object.assign(
    new Error(
      'HTTP 409: {"detail":"Run run-1 is not active on this worker and cannot be cancelled"}',
    ),
    { status: 409 },
  );

  expect(isRunNotCancellableError(error)).toBe(false);
});

test("swallows terminal-state cancel 409 and clears stale key", async () => {
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:thread-1", "run-1");
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal(
    "fetch",
    rs.fn(async () => {
      return new Response(
        JSON.stringify({
          detail: "Run run-1 is not cancellable (status: success)",
        }),
        { status: 409 },
      );
    }),
  );

  // Resolves (no throw) — cancelling an already-finished run is a no-op.
  await expect(
    getAPIClient(true).runs.cancel("thread-1", "run-1"),
  ).resolves.toBeUndefined();

  expect(sessionStorage.removeItem).toHaveBeenCalledWith("lg:stream:thread-1");
});

test("rethrows not-active-on-worker cancel 409", async () => {
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:thread-1", "run-1");
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal(
    "fetch",
    rs.fn(async () => {
      return new Response(
        JSON.stringify({
          detail:
            "Run run-1 is not active on this worker and cannot be cancelled",
        }),
        { status: 409 },
      );
    }),
  );

  await expect(
    getAPIClient(true).runs.cancel("thread-1", "run-1"),
  ).rejects.toThrow("HTTP 409");

  expect(sessionStorage.removeItem).not.toHaveBeenCalled();
});

test("short-circuits reconnect to a terminal run", async () => {
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:thread-1", "run-1");
  const fetchFn = rs.fn(async (url: string | URL) => {
    const path = url.toString();
    // Preflight GET /threads/{tid}/runs/{runId} reports a finished run.
    if (path.endsWith("/runs/run-1")) {
      return new Response(JSON.stringify({ status: "success" }), {
        status: 200,
      });
    }
    // If join were attempted it must never run; fail loudly if it does.
    return new Response(JSON.stringify({ detail: "unexpected join" }), {
      status: 500,
    });
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal("fetch", fetchFn);

  const gen = getAPIClient(true).runs.joinStream("thread-1", "run-1");
  await expect(gen.next()).resolves.toMatchObject({ done: true });

  // Preflight only — no stream/join request beyond the GET.
  expect(fetchFn).toHaveBeenCalledTimes(1);
  expect(sessionStorage.removeItem).toHaveBeenCalledWith("lg:stream:thread-1");
});

test("hydrates the active run input before replaying an incremental stream", async () => {
  const sessionStorage = makeSessionStorage();
  const fetchFn = rs.fn(async (url: string | URL) => {
    const path = new URL(url.toString()).pathname;
    if (path.endsWith("/runs/run-input")) {
      return new Response(
        JSON.stringify({
          status: "running",
          kwargs: {
            input: {
              messages: [
                { id: "human-2", type: "human", content: "Second question" },
              ],
            },
          },
        }),
        { status: 200 },
      );
    }
    if (path.endsWith("/threads/thread-input/state")) {
      return new Response(
        JSON.stringify({
          values: {
            messages: [
              { id: "human-1", type: "human", content: "First question" },
              {
                id: "human-2",
                type: "system",
                content: "Hidden context",
                additional_kwargs: { hide_from_ui: true },
              },
            ],
          },
        }),
        { status: 200 },
      );
    }
    if (path.endsWith("/runs/run-input/stream")) {
      return makeSSEResponse("event: end\ndata: null\n\n");
    }
    return new Response(JSON.stringify({ detail: "unexpected request" }), {
      status: 500,
    });
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal("fetch", fetchFn);

  const entries: Array<{ event: string; data: unknown }> = [];
  for await (const entry of getAPIClient(true).runs.joinStream(
    "thread-input",
    "run-input",
  )) {
    entries.push(entry);
  }

  expect(entries[0]).toMatchObject({
    event: "values",
    data: {
      messages: [
        { id: "human-1", content: "First question" },
        { id: "human-2", content: "Second question" },
      ],
    },
  });
  expect(
    (entries[0]?.data as { messages: Array<{ id: string }> }).messages,
  ).toHaveLength(2);
});

test("rejoining a scheduled run shows its launch once", async () => {
  const origin = {
    task_id: "task-1",
    task_run_id: "task-run-x",
    trigger: "scheduled",
    run_number: 2,
    scheduled_for: "2026-10-05T12:21:53+00:00",
    timezone: "Asia/Shanghai",
    task_title: "Release checklist",
    instructions: "Check the list.",
    stop_condition: null,
    standing_notes: [],
  };
  const launched = {
    id: "scheduled-x",
    type: "human",
    content: "Check the list.",
    additional_kwargs: { deerflow_scheduled_origin: origin },
  };
  const fetchFn = rs.fn(async (url: string | URL) => {
    const path = new URL(url.toString()).pathname;
    if (path.endsWith("/runs/run-scheduled")) {
      return new Response(
        JSON.stringify({
          status: "running",
          kwargs: { input: { messages: [launched] } },
        }),
        { status: 200 },
      );
    }
    if (path.endsWith("/threads/thread-scheduled/state")) {
      return new Response(
        JSON.stringify({
          values: {
            messages: [
              {
                id: "scheduled-x",
                type: "system",
                content: "<system-reminder>date</system-reminder>",
                additional_kwargs: { hide_from_ui: true },
              },
              { ...launched, id: "scheduled-x__user" },
            ],
          },
        }),
        { status: 200 },
      );
    }
    if (path.endsWith("/runs/run-scheduled/stream")) {
      return makeSSEResponse("event: end\ndata: null\n\n");
    }
    return new Response(JSON.stringify({ detail: "unexpected request" }), {
      status: 500,
    });
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage: makeSessionStorage(),
  });
  rs.stubGlobal("fetch", fetchFn);

  const entries: Array<{ event: string; data: unknown }> = [];
  for await (const entry of getAPIClient(true).runs.joinStream(
    "thread-scheduled",
    "run-scheduled",
  )) {
    entries.push(entry);
  }

  const messages = (entries[0]?.data as { messages: Message[] }).messages;
  expect(messages.map((message) => message.id)).toEqual([
    "scheduled-x",
    "scheduled-x__user",
  ]);
  const humans = getMessageGroups(messages).filter(
    (group) => group.type === "human",
  );
  expect(humans).toHaveLength(1);
  expect(
    humans[0]?.type === "human" && humans[0].scheduledOrigin?.task_id,
  ).toBe("task-1");
});

test("continues reconnect when durable state hydration fails", async () => {
  const fetchFn = rs.fn(async (url: string | URL) => {
    const path = new URL(url.toString()).pathname;
    if (path.endsWith("/runs/run-no-state")) {
      return new Response(
        JSON.stringify({
          status: "running",
          kwargs: {
            input: {
              messages: [{ id: "human-2", type: "human", content: "Second" }],
            },
          },
        }),
        { status: 200 },
      );
    }
    if (path.endsWith("/threads/thread-no-state/state")) {
      return new Response(JSON.stringify({ detail: "state unavailable" }), {
        status: 404,
      });
    }
    if (path.endsWith("/runs/run-no-state/stream")) {
      return makeSSEResponse("event: end\ndata: null\n\n");
    }
    return new Response(JSON.stringify({ detail: "unexpected request" }), {
      status: 500,
    });
  });
  rs.stubGlobal("fetch", fetchFn);

  const entries: Array<{ event: string; data: unknown }> = [];
  for await (const entry of getAPIClient(true).runs.joinStream(
    "thread-no-state",
    "run-no-state",
  )) {
    entries.push(entry);
  }

  expect(entries).toEqual([{ event: "end", data: null }]);
  expect(fetchFn).toHaveBeenCalledTimes(3);
});

test("falls back to join when preflight cannot resolve the run", async () => {
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:thread-1", "run-1");
  const fetchFn = rs.fn(async (url: string | URL) => {
    const path = url.toString();
    // Preflight GET 404s (record evicted) — must fall back to join.
    if (path.endsWith("/runs/run-1")) {
      return new Response(JSON.stringify({ detail: "Run run-1 not found" }), {
        status: 404,
      });
    }
    // Join then surfaces the inactive-stream 409 and clears the key.
    return new Response(
      JSON.stringify({
        detail: "Run run-1 is not active on this worker and cannot be streamed",
      }),
      { status: 409 },
    );
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal("fetch", fetchFn);

  await expect(
    getAPIClient(true).runs.joinStream("thread-1", "run-1").next(),
  ).resolves.toMatchObject({ done: true });

  expect(sessionStorage.removeItem).toHaveBeenCalledWith("lg:stream:thread-1");
});

test("proceeds to join when the run is still active", async () => {
  // Positive path: a running/pending run must NOT be short-circuited — the
  // preflight must let the real join through so an in-flight stream can be
  // rejoined. Proves the guard does not over-eagerly skip active runs.
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:thread-1", "run-1");
  const fetchFn = rs.fn(async (url: string | URL) => {
    const path = url.toString();
    // Preflight GET reports an active run.
    if (path.endsWith("/runs/run-1")) {
      return new Response(JSON.stringify({ status: "running" }), {
        status: 200,
      });
    }
    // The real join is attempted (here it surfaces the inactive-stream 409,
    // which the wrapper catches and clears the key — same path as production).
    return new Response(
      JSON.stringify({
        detail: "Run run-1 is not active on this worker and cannot be streamed",
      }),
      { status: 409 },
    );
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal("fetch", fetchFn);

  await expect(
    getAPIClient(true).runs.joinStream("thread-1", "run-1").next(),
  ).resolves.toMatchObject({ done: true });

  // Two requests: preflight GET + the real join. A short-circuit would be one.
  expect(fetchFn).toHaveBeenCalledTimes(2);
  expect(sessionStorage.removeItem).toHaveBeenCalledWith("lg:stream:thread-1");
});

test("requests incremental modes for initial and rejoined chat streams", async () => {
  const sessionStorage = makeSessionStorage();
  let initialStreamBody: Record<string, unknown> | undefined;
  let joinedStreamModes: unknown;
  const fetchFn = rs.fn(async (url: string | URL, init?: RequestInit) => {
    const requestUrl = new URL(url.toString());
    if (requestUrl.pathname.endsWith("/threads/thread-modes/runs/stream")) {
      if (typeof init?.body !== "string") {
        throw new Error("Expected a JSON request body for the initial stream");
      }
      initialStreamBody = JSON.parse(init.body);
      return makeSSEResponse("event: end\ndata: null\n\n", {
        "Content-Location": "/threads/thread-modes/runs/run-modes",
      });
    }
    if (requestUrl.pathname.endsWith("/runs/run-modes")) {
      return new Response(JSON.stringify({ status: "running" }), {
        status: 200,
      });
    }
    if (requestUrl.pathname.endsWith("/runs/run-modes/stream")) {
      joinedStreamModes = JSON.parse(
        requestUrl.searchParams.get("stream_mode") ?? "null",
      );
      return makeSSEResponse("event: end\ndata: null\n\n");
    }
    return new Response(JSON.stringify({ detail: "unexpected request" }), {
      status: 500,
    });
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal("fetch", fetchFn);

  for await (const _entry of getAPIClient(true).runs.stream(
    "thread-modes",
    "lead_agent",
    { streamMode: ["values"] },
  )) {
    // Drain the initial stream so its lazy request is issued.
    void _entry;
  }
  for await (const _entry of getAPIClient(true).runs.joinStream(
    "thread-modes",
    "run-modes",
    { streamMode: ["values"] },
  )) {
    // Drain the rejoined stream so its lazy request is issued.
    void _entry;
  }

  const incrementalModes = ["messages-tuple", "updates", "custom"];
  expect(initialStreamBody?.stream_mode).toEqual(incrementalModes);
  expect(joinedStreamModes).toEqual(incrementalModes);
});

test("passes AbortSignals through initial and directly-signalled join streams", async () => {
  const sessionStorage = makeSessionStorage();
  const initialController = new AbortController();
  const joinController = new AbortController();
  let initialSignal: AbortSignal | null | undefined;
  let joinSignal: AbortSignal | null | undefined;
  const fetchFn = rs.fn(async (url: string | URL, init?: RequestInit) => {
    const requestUrl = new URL(url.toString());
    if (requestUrl.pathname.endsWith("/threads/thread-signal/runs/stream")) {
      initialSignal = init?.signal;
      return makeSSEResponse("event: end\ndata: null\n\n", {
        "Content-Location": "/threads/thread-signal/runs/run-signal",
      });
    }
    if (requestUrl.pathname.endsWith("/runs/run-signal")) {
      return new Response(JSON.stringify({ status: "running" }), {
        status: 200,
      });
    }
    if (requestUrl.pathname.endsWith("/runs/run-signal/stream")) {
      joinSignal = init?.signal;
      return makeSSEResponse("event: end\ndata: null\n\n");
    }
    return new Response(JSON.stringify({ detail: "unexpected request" }), {
      status: 500,
    });
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal("fetch", fetchFn);

  for await (const _entry of getAPIClient(true).runs.stream(
    "thread-signal",
    "lead_agent",
    { signal: initialController.signal },
  )) {
    void _entry;
  }
  for await (const _entry of getAPIClient(true).runs.joinStream(
    "thread-signal",
    "run-signal",
    joinController.signal,
  )) {
    void _entry;
  }

  expect(initialSignal).toBe(initialController.signal);
  expect(joinSignal).toBe(joinController.signal);
});

test("recovers a join stream gap from durable state and resumes after the retained tail", async () => {
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:thread-1", "run-1");
  const gap = {
    code: "stream_replay_gap",
    run_id: "run-1",
    requested_event_id: "1-0",
    earliest_available_event_id: "2-0",
    latest_available_event_id: "3-0",
    recovery: "reload_durable_state",
  };
  const recoveryRequests: RequestInit[] = [];
  const fetchFn = rs.fn(async (url: string | URL, init?: RequestInit) => {
    const path = url.toString();
    if (path.endsWith("/runs/run-1")) {
      return new Response(
        JSON.stringify({
          status: "running",
          kwargs: {
            input: {
              messages: [
                {
                  id: "human-2",
                  type: "human",
                  content: "Second question",
                },
              ],
            },
          },
        }),
        {
          status: 200,
        },
      );
    }
    if (path.includes("/runs/run-1/stream")) {
      recoveryRequests.push(init ?? {});
      if (recoveryRequests.length === 1) {
        return makeSSEResponse(`event: gap\ndata: ${JSON.stringify(gap)}\n\n`);
      }
      return makeSSEResponse("event: end\ndata: null\n\n");
    }
    if (path.includes("/threads/thread-1/state")) {
      return new Response(
        JSON.stringify({
          values: {
            messages: [
              { id: "human-1", type: "human", content: "First question" },
            ],
          },
          next: [],
          tasks: [],
          metadata: {},
          created_at: null,
          checkpoint: {},
          parent_checkpoint: null,
        }),
        { status: 200 },
      );
    }
    return new Response(JSON.stringify({ detail: "unexpected request" }), {
      status: 500,
    });
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal("fetch", fetchFn);

  const received: Array<{ id?: string; event: string; data: unknown }> = [];
  for await (const entry of getAPIClient(true).runs.joinStream(
    "thread-1",
    "run-1",
    { lastEventId: "1-0" },
  )) {
    received.push(entry);
  }

  expect(received).toEqual([
    {
      event: "values",
      data: {
        messages: [
          { id: "human-1", type: "human", content: "First question" },
          { id: "human-2", type: "human", content: "Second question" },
        ],
      },
    },
    {
      event: "custom",
      data: { type: "stream_replay_gap", ...gap },
    },
    {
      event: "values",
      data: {
        messages: [
          { id: "human-1", type: "human", content: "First question" },
          { id: "human-2", type: "human", content: "Second question" },
        ],
      },
    },
    { event: "end", data: null },
  ]);
  expect(new Headers(recoveryRequests[1]?.headers).get("Last-Event-ID")).toBe(
    "3-0",
  );
  expect(sessionStorage.getItem("lg:stream:thread-1")).toBe("run-1");
});

test.each([
  ["initial", "another run"],
  ["join", "another run"],
  ["initial", "the same run"],
  ["join", "the same run"],
])(
  "handles %s stream gap recovery when %s claims the reconnect pointer",
  async (kind, claimant) => {
    const sessionStorage = makeSessionStorage();
    const threadId = "thread-gap-pointer";
    const runId = "run-gap-pointer";
    const claimedRunId = claimant === "the same run" ? runId : "run-newer";
    const key = "lg:stream:" + threadId;
    sessionStorage.setItem(key, runId);
    const gap = {
      code: "stream_replay_gap",
      run_id: runId,
      requested_event_id: "1-0",
      earliest_available_event_id: "2-0",
      latest_available_event_id: "3-0",
      recovery: "reload_durable_state",
    };
    let startStateRead: () => void = () => undefined;
    let finishStateRead: (response: Response) => void = () => undefined;
    const stateReadStarted = new Promise<void>((resolve) => {
      startStateRead = resolve;
    });
    const stateResponse = new Promise<Response>((resolve) => {
      finishStateRead = resolve;
    });
    const recoveryHeaders: Headers[] = [];
    const fetchFn = rs.fn(async (url: string | URL, init?: RequestInit) => {
      const path = String(url);
      if (path.endsWith("/runs/" + runId)) {
        return new Response(JSON.stringify({ status: "running" }));
      }
      if (path.endsWith("/threads/" + threadId + "/state")) {
        startStateRead();
        return stateResponse;
      }
      if (
        path.endsWith("/runs/stream") ||
        (path.includes("/runs/" + runId + "/stream") &&
          !new Headers(init?.headers).has("Last-Event-ID"))
      ) {
        return makeSSEResponse(
          "event: gap\ndata: " + JSON.stringify(gap) + "\n\n",
          {
            "Content-Location": "/threads/" + threadId + "/runs/" + runId,
          },
        );
      }
      if (path.includes("/runs/" + runId + "/stream")) {
        recoveryHeaders.push(new Headers(init?.headers));
        return makeSSEResponse("event: end\ndata: null\n\n");
      }
      throw new Error("Unexpected request: " + path);
    });
    rs.stubGlobal("window", {
      location: { origin: "http://localhost:2026" },
      sessionStorage,
    });
    rs.stubGlobal("fetch", fetchFn);

    const client = getAPIClient(true);
    const stream =
      kind === "initial"
        ? client.runs.stream(threadId, "lead_agent", {})
        : client.runs.joinStream(threadId, runId);
    await expect(stream.next()).resolves.toEqual({
      done: false,
      value: { event: "custom", data: { type: "stream_replay_gap", ...gap } },
    });
    expect(sessionStorage.getItem(key)).toBeNull();

    const snapshot = stream.next();
    await stateReadStarted;
    sessionStorage.setItem(key, claimedRunId);
    sessionStorage.setItem.mockClear();
    sessionStorage.removeItem.mockClear();
    finishStateRead(new Response(JSON.stringify({ values: { messages: [] } })));

    await expect(snapshot).resolves.toEqual({
      done: false,
      value: { event: "values", data: { messages: [] } },
    });
    await expect(stream.next()).resolves.toEqual({
      done: false,
      value: { event: "end", data: null },
    });
    expect(recoveryHeaders).toHaveLength(1);
    expect(recoveryHeaders[0]?.get("Last-Event-ID")).toBe("3-0");
    expect(sessionStorage.getItem(key)).toBe(claimedRunId);
    if (claimedRunId === runId) {
      expect(sessionStorage.setItem).toHaveBeenCalledTimes(1);
      expect(sessionStorage.setItem).toHaveBeenCalledWith(key, runId);
    } else {
      expect(sessionStorage.setItem).not.toHaveBeenCalled();
    }
    expect(sessionStorage.removeItem).not.toHaveBeenCalled();
    await expect(stream.next()).resolves.toEqual({
      done: true,
      value: undefined,
    });
  },
);

async function recoverInitialStream(submitted: Message, checkpoint: Message[]) {
  const sessionStorage = makeSessionStorage();
  const gap = {
    code: "stream_replay_gap",
    run_id: "run-2",
    requested_event_id: null,
    earliest_available_event_id: "4-0",
    latest_available_event_id: "5-0",
    recovery: "reload_durable_state",
  };
  const recoveryHeaders: Headers[] = [];
  const fetchFn = rs.fn(async (url: string | URL, init?: RequestInit) => {
    const path = url.toString();
    if (path.endsWith("/threads/thread-2/runs/stream")) {
      return makeSSEResponse(`event: gap\ndata: ${JSON.stringify(gap)}\n\n`, {
        "Content-Location": "/threads/thread-2/runs/run-2",
      });
    }
    if (path.includes("/threads/thread-2/state")) {
      return new Response(
        JSON.stringify({
          values: { messages: checkpoint },
        }),
        { status: 200 },
      );
    }
    if (path.includes("/runs/run-2/stream")) {
      recoveryHeaders.push(new Headers(init?.headers));
      return makeSSEResponse("event: end\ndata: null\n\n");
    }
    return new Response(JSON.stringify({ detail: "unexpected request" }), {
      status: 500,
    });
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal("fetch", fetchFn);

  const received: Array<{ id?: string; event: string; data: unknown }> = [];
  for await (const entry of getAPIClient(true).runs.stream(
    "thread-2",
    "lead_agent",
    {
      input: {
        messages: [submitted],
      },
      streamResumable: true,
    },
  )) {
    received.push(entry);
  }

  expect(received.map((entry) => entry.event)).toEqual([
    "custom",
    "values",
    "end",
  ]);
  expect(received[0]?.data).toEqual({ type: "stream_replay_gap", ...gap });
  expect(fetchFn).toHaveBeenCalledTimes(3);
  expect(recoveryHeaders[0]?.get("Last-Event-ID")).toBe("5-0");
  expect(sessionStorage.getItem("lg:stream:thread-2")).toBe("run-2");
  return received[1]?.data;
}

const gapQuestion = {
  id: "human-2",
  type: "human",
  content: "Second question",
} satisfies Message;
const gapControl = {
  id: gapQuestion.id,
  type: "system",
  content: "Hidden context",
  additional_kwargs: { hide_from_ui: true, deerflow_seq: 2 },
} satisfies Message;
const gapEcho = {
  ...gapQuestion,
  id: "human-2__user",
  additional_kwargs: { deerflow_seq: 3 },
};
const previousAnswer = {
  id: "prior",
  type: "ai",
  content: "Previous answer",
} satisfies Message;
const restoredAnswer = {
  id: "current",
  type: "ai",
  content: "Current answer",
} satisfies Message;

test.each([
  {
    name: "missing echo",
    checkpoint: [previousAnswer],
    expected: [previousAnswer, gapQuestion],
  },
  {
    name: "hidden copy",
    checkpoint: [previousAnswer, gapControl, restoredAnswer],
    expected: [
      previousAnswer,
      withRecoveredInputSeq(gapQuestion, 2),
      restoredAnswer,
    ],
  },
  {
    name: "visible echo with the original ID",
    checkpoint: [previousAnswer, gapQuestion, restoredAnswer],
    expected: [previousAnswer, gapQuestion, restoredAnswer],
  },
  {
    name: "visible rekeyed echo",
    checkpoint: [previousAnswer, gapEcho, restoredAnswer],
    expected: [previousAnswer, gapEcho, restoredAnswer],
  },
])(
  "recovers a gap emitted by the initial run stream ($name)",
  async ({ checkpoint, expected }) => {
    expect(await recoverInitialStream(gapQuestion, checkpoint)).toEqual({
      messages: expected,
    });
  },
);

test("keeps a hidden submitted input hidden during gap recovery", async () => {
  const hiddenInput = {
    ...gapQuestion,
    additional_kwargs: { hide_from_ui: true },
  };
  expect(await recoverInitialStream(hiddenInput, [gapControl])).toEqual({
    messages: [gapControl],
  });
});

test("recovers from stream replay gap with null retained bounds", async () => {
  const sessionStorage = makeSessionStorage();
  const gap = {
    code: "stream_replay_gap",
    run_id: "run-null-bounds",
    requested_event_id: "1-0",
    earliest_available_event_id: null,
    latest_available_event_id: null,
    recovery: "reload_durable_state",
  };
  let recoveryLastEventId: string | null = "sentinel";
  const fetchFn = rs.fn(async (url: string | URL, init?: RequestInit) => {
    const path = url.toString();
    if (path.endsWith("/threads/thread-null/runs/stream")) {
      return makeSSEResponse(`event: gap\ndata: ${JSON.stringify(gap)}\n\n`, {
        "Content-Location": "/threads/thread-null/runs/run-null-bounds",
      });
    }
    if (path.includes("/threads/thread-null/state")) {
      return new Response(
        JSON.stringify({
          values: { messages: [{ type: "ai", content: "checkpoint" }] },
        }),
        { status: 200 },
      );
    }
    if (path.includes("/runs/run-null-bounds/stream")) {
      const headers = new Headers(init?.headers);
      recoveryLastEventId = headers.get("Last-Event-ID");
      return makeSSEResponse("event: end\ndata: null\n\n");
    }
    return new Response(JSON.stringify({ detail: "unexpected request" }), {
      status: 500,
    });
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal("fetch", fetchFn);

  const received: Array<{ id?: string; event: string; data: unknown }> = [];
  for await (const entry of getAPIClient(true).runs.stream(
    "thread-null",
    "lead_agent",
    { streamResumable: true },
  )) {
    received.push(entry);
  }

  expect(received).toEqual([
    {
      event: "custom",
      data: { type: "stream_replay_gap", ...gap },
    },
    {
      event: "values",
      data: { messages: [{ type: "ai", content: "checkpoint" }] },
    },
    { event: "end", data: null },
  ]);
  expect(recoveryLastEventId).toBeNull();
});

test("clears reconnect metadata when an initial stream gap resume is inactive", async () => {
  const sessionStorage = makeSessionStorage();
  const gap = {
    code: "stream_replay_gap",
    run_id: "run-inactive-resume",
    requested_event_id: null,
    earliest_available_event_id: "4-0",
    latest_available_event_id: "5-0",
    recovery: "reload_durable_state",
  };
  let recoveryRequests = 0;
  const fetchFn = rs.fn(async (url: string | URL) => {
    const path = url.toString();
    if (path.endsWith("/threads/thread-inactive-resume/runs/stream")) {
      return makeSSEResponse(`event: gap\ndata: ${JSON.stringify(gap)}\n\n`, {
        "Content-Location":
          "/threads/thread-inactive-resume/runs/run-inactive-resume",
      });
    }
    if (path.includes("/threads/thread-inactive-resume/state")) {
      return new Response(
        JSON.stringify({
          values: { messages: [{ type: "ai", content: "checkpoint" }] },
        }),
        { status: 200 },
      );
    }
    if (path.includes("/runs/run-inactive-resume/stream")) {
      recoveryRequests += 1;
      return new Response(
        JSON.stringify({
          detail:
            "Run run-inactive-resume is not active on this worker and cannot be streamed",
        }),
        { status: 409 },
      );
    }
    return new Response(JSON.stringify({ detail: "unexpected request" }), {
      status: 500,
    });
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal("fetch", fetchFn);

  const stream = getAPIClient(true).runs.stream(
    "thread-inactive-resume",
    "lead_agent",
    { streamResumable: true },
  );

  await expect(stream.next()).resolves.toMatchObject({
    done: false,
    value: {
      event: "custom",
      data: { type: "stream_replay_gap", ...gap },
    },
  });
  await expect(stream.next()).resolves.toMatchObject({
    done: false,
    value: {
      event: "values",
      data: { messages: [{ type: "ai", content: "checkpoint" }] },
    },
  });
  await expect(stream.next()).resolves.toMatchObject({ done: true });

  expect(recoveryRequests).toBe(1);
  expect(sessionStorage.getItem("lg:stream:thread-inactive-resume")).toBeNull();
});

test("stops after five consecutive stream gap recoveries", async () => {
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:thread-gap-loop", "run-gap-loop");
  let streamCalls = 0;
  let stateCalls = 0;
  const fetchFn = rs.fn(async (url: string | URL) => {
    const path = url.toString();
    if (path.endsWith("/runs/run-gap-loop")) {
      return new Response(JSON.stringify({ status: "running" }), {
        status: 200,
      });
    }
    if (path.includes("/runs/run-gap-loop/stream")) {
      streamCalls += 1;
      const gap = {
        code: "stream_replay_gap",
        run_id: "run-gap-loop",
        requested_event_id: `${streamCalls}-0`,
        earliest_available_event_id: `${streamCalls + 1}-0`,
        latest_available_event_id: `${streamCalls + 2}-0`,
        recovery: "reload_durable_state",
      };
      return makeSSEResponse(`event: gap\ndata: ${JSON.stringify(gap)}\n\n`);
    }
    if (path.includes("/threads/thread-gap-loop/state")) {
      stateCalls += 1;
      return new Response(JSON.stringify({ values: { messages: [] } }), {
        status: 200,
      });
    }
    return new Response(JSON.stringify({ detail: "unexpected request" }), {
      status: 500,
    });
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal("fetch", fetchFn);

  const consume = async () => {
    for await (const entry of getAPIClient(true).runs.joinStream(
      "thread-gap-loop",
      "run-gap-loop",
      { lastEventId: "1-0" },
    )) {
      // Drain until the recovery budget is exhausted.
      void entry;
    }
  };

  await expect(consume()).rejects.toBeInstanceOf(StreamReplayGapError);
  expect(streamCalls).toBe(6);
  expect(stateCalls).toBe(5);
});

test("surfaces durable-state recovery failures as a structured gap error", async () => {
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:thread-gap-state", "run-gap-state");
  sessionStorage.setItem.mockClear();
  const gap = {
    code: "stream_replay_gap",
    run_id: "run-gap-state",
    requested_event_id: "1-0",
    earliest_available_event_id: "2-0",
    latest_available_event_id: "3-0",
    recovery: "reload_durable_state",
  };
  const fetchFn = rs.fn(async (url: string | URL) => {
    const path = url.toString();
    if (path.endsWith("/runs/run-gap-state")) {
      return new Response(JSON.stringify({ status: "running" }), {
        status: 200,
      });
    }
    if (path.includes("/runs/run-gap-state/stream")) {
      return makeSSEResponse(`event: gap\ndata: ${JSON.stringify(gap)}\n\n`);
    }
    if (path.includes("/threads/thread-gap-state/state")) {
      return new Response(JSON.stringify({ detail: "state unavailable" }), {
        status: 404,
      });
    }
    return new Response(JSON.stringify({ detail: "unexpected request" }), {
      status: 500,
    });
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal("fetch", fetchFn);

  const consume = async () => {
    for await (const entry of getAPIClient(true).runs.joinStream(
      "thread-gap-state",
      "run-gap-state",
      { lastEventId: "1-0" },
    )) {
      void entry;
    }
  };

  const error = await consume().catch((cause: unknown) => cause);
  expect(error).toBeInstanceOf(StreamReplayGapError);
  expect(error).toMatchObject({
    gap,
    recoveryAttempts: 1,
    recoveryCause: expect.any(Error),
  });
  expect(sessionStorage.removeItem).toHaveBeenCalledWith(
    "lg:stream:thread-gap-state",
  );
  expect(sessionStorage.setItem).not.toHaveBeenCalledWith(
    "lg:stream:thread-gap-state",
    "run-gap-state",
  );
});

test("short-circuits reconnect to an interrupted (user-cancelled) run", async () => {
  // Regression: interrupted is a persisted terminal status written by
  // RunManager.cancel(). Reconnecting to it must short-circuit like other
  // terminal states, otherwise — once the bridge is reaped — joinStream blocks
  // forever and isLoading sticks. Keeps the frontend status set aligned with
  // the backend RunStatus contract.
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:thread-1", "run-1");
  const fetchFn = rs.fn(async (url: string | URL) => {
    const path = url.toString();
    if (path.endsWith("/runs/run-1")) {
      return new Response(JSON.stringify({ status: "interrupted" }), {
        status: 200,
      });
    }
    return new Response(JSON.stringify({ detail: "unexpected join" }), {
      status: 500,
    });
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal("fetch", fetchFn);

  const gen = getAPIClient(true).runs.joinStream("thread-1", "run-1");
  await expect(gen.next()).resolves.toMatchObject({ done: true });

  expect(fetchFn).toHaveBeenCalledTimes(1);
  expect(sessionStorage.removeItem).toHaveBeenCalledWith("lg:stream:thread-1");
});

test.each(["initial", "join"] as const)(
  "rejects replay gaps for another run on the %s stream",
  async (source) => {
    const sessionStorage = makeSessionStorage();
    sessionStorage.setItem("lg:stream:thread-guard", "run-newer");
    sessionStorage.removeItem.mockClear();
    sessionStorage.setItem.mockClear();
    const gap = {
      code: "stream_replay_gap",
      run_id: "run-other",
      requested_event_id: "1-0",
      earliest_available_event_id: "2-0",
      latest_available_event_id: "3-0",
      recovery: "reload_durable_state",
    };
    const fetchFn = rs.fn(async (url: string | URL) => {
      const path = new URL(url.toString()).pathname;
      if (path.endsWith("/runs/run-guard")) {
        return new Response(JSON.stringify({ status: "running" }));
      }
      if (
        path.endsWith("/runs/stream") ||
        path.endsWith("/runs/run-guard/stream")
      ) {
        return makeSSEResponse(`event: gap\ndata: ${JSON.stringify(gap)}\n\n`, {
          "Content-Location": "/threads/thread-guard/runs/run-guard",
        });
      }
      return new Response(JSON.stringify({ values: { messages: [] } }));
    });
    rs.stubGlobal("window", {
      location: { origin: "http://localhost:2026" },
      sessionStorage,
    });
    rs.stubGlobal("fetch", fetchFn);

    const client = getAPIClient(true);
    const stream =
      source === "initial"
        ? client.runs.stream("thread-guard", "lead_agent", {})
        : client.runs.joinStream("thread-guard", "run-guard");

    await expect(stream.next()).rejects.toThrow(
      "Stream replay gap does not match the active thread run.",
    );
    expect(fetchFn).toHaveBeenCalledTimes(source === "initial" ? 1 : 2);
    expect(sessionStorage.getItem("lg:stream:thread-guard")).toBe("run-newer");
    expect(sessionStorage.removeItem).not.toHaveBeenCalled();
    expect(sessionStorage.setItem).not.toHaveBeenCalled();
  },
);

test.each(["initial", "join"] as const)(
  "propagates cancellation during %s stream gap recovery without rejoining",
  async (source) => {
    const sessionStorage = makeSessionStorage();
    sessionStorage.setItem("lg:stream:thread-abort", "run-abort");
    sessionStorage.setItem.mockClear();
    const controller = new AbortController();
    const abortError = new DOMException(
      "AbortError: Recovery cancelled",
      "AbortError",
    );
    const gap = {
      code: "stream_replay_gap",
      run_id: "run-abort",
      requested_event_id: "1-0",
      earliest_available_event_id: "2-0",
      latest_available_event_id: "3-0",
      recovery: "reload_durable_state",
    };
    const fetchFn = rs.fn(async (url: string | URL, init?: RequestInit) => {
      const path = new URL(url.toString()).pathname;
      if (path.endsWith("/runs/run-abort")) {
        return new Response(JSON.stringify({ status: "running" }));
      }
      if (
        path.endsWith("/runs/stream") ||
        path.endsWith("/runs/run-abort/stream")
      ) {
        return makeSSEResponse(`event: gap\ndata: ${JSON.stringify(gap)}\n\n`, {
          "Content-Location": "/threads/thread-abort/runs/run-abort",
        });
      }
      if (path.endsWith("/threads/thread-abort/state")) {
        expect(init?.signal).toBe(controller.signal);
        controller.abort();
        throw abortError;
      }
      throw new Error(`Unexpected request: ${path}`);
    });
    rs.stubGlobal("window", {
      location: { origin: "http://localhost:2026" },
      sessionStorage,
    });
    rs.stubGlobal("fetch", fetchFn);

    const client = getAPIClient(true);
    const options = { signal: controller.signal };
    const stream =
      source === "initial"
        ? client.runs.stream("thread-abort", "lead_agent", options)
        : client.runs.joinStream("thread-abort", "run-abort", options);

    await expect(stream.next()).resolves.toMatchObject({
      done: false,
      value: { event: "custom", data: { type: "stream_replay_gap", ...gap } },
    });
    await expect(stream.next()).rejects.toBe(abortError);
    expect(fetchFn).toHaveBeenCalledTimes(source === "initial" ? 2 : 3);
    expect(sessionStorage.getItem("lg:stream:thread-abort")).toBeNull();
    expect(sessionStorage.setItem).not.toHaveBeenCalled();
  },
);

test("sends the Gateway session with every LangGraph request", async () => {
  // A direct Gateway URL is cross-origin, and the browser drops the session
  // cookie unless the request asks for credentials. The SDK never does, so
  // every request (including stream recovery GETs) must get it from the hook.
  const encoder = new TextEncoder();
  let interruptStream: (() => void) | undefined;
  const interruptedBody = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(
        encoder.encode("id: 1-0\nevent: custom\ndata: {}\n\n"),
      );
      interruptStream = () => {
        controller.error(new TypeError("connection interrupted"));
      };
    },
  });
  const requests: Array<{
    method: string;
    path: string;
    credentials: RequestCredentials | undefined;
    csrf: string | null;
  }> = [];
  const fetchFn = rs.fn(async (url: string | URL, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const path = new URL(url).pathname.replace("/mock/api", "");
    requests.push({
      method,
      path,
      credentials: init?.credentials,
      csrf: new Headers(init?.headers).get("X-CSRF-Token"),
    });
    if (path === "/threads/t-session/runs/stream") {
      return new Response(interruptedBody, {
        status: 200,
        headers: {
          "Content-Type": "text/event-stream",
          "Content-Location": "/threads/t-session/runs/r-session",
          Location: "/threads/t-session/runs/r-session/stream",
        },
      });
    }
    if (path.endsWith("/stream")) {
      return makeSSEResponse("id: 2-0\nevent: end\ndata: null\n\n");
    }
    if (path === "/threads/t-session/runs/r-session") {
      return Response.json({ run_id: "r-session", status: "running" });
    }
    return Response.json([]);
  });
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage: makeSessionStorage(),
  });
  rs.stubGlobal("document", { cookie: "csrf_token=csrf-session" });
  rs.stubGlobal("fetch", fetchFn);
  rs.stubGlobal("setTimeout", (callback: () => void) => {
    callback();
    return 0;
  });

  const client = getAPIClient(true);
  await client.threads.search({ limit: 1 });
  await client.threads.getHistory("t-session");
  for await (const entry of client.runs.stream("t-session", "lead_agent", {
    input: { messages: [] },
  })) {
    if ("id" in entry && entry.id === "1-0") {
      interruptStream?.();
    }
  }
  for await (const entry of client.runs.joinStream("t-session", "r-session")) {
    void entry;
  }
  await client.runs.cancel("t-session", "r-session");

  expect(requests.map(({ method, path }) => `${method} ${path}`)).toEqual([
    "POST /threads/search",
    "POST /threads/t-session/history",
    "POST /threads/t-session/runs/stream",
    "GET /threads/t-session/runs/r-session/stream",
    "GET /threads/t-session/runs/r-session",
    "GET /threads/t-session/runs/r-session/stream",
    "POST /threads/t-session/runs/r-session/cancel",
  ]);
  for (const request of requests) {
    expect(request.credentials).toBe("include");
    expect(request.csrf).toBe(request.method === "GET" ? null : "csrf-session");
  }
});

test("an aborted thread read sends no live request and frees its slot", async () => {
  const requests: Array<{ path: string; aborted: boolean }> = [];
  const releases: Array<() => void> = [];
  const fetchFn = rs.fn(
    (url: string | URL, init?: RequestInit) =>
      new Promise<Response>((resolve, reject) => {
        const signal = init?.signal;
        requests.push({
          path: new URL(url).pathname.replace("/mock/api", ""),
          aborted: signal?.aborted ?? false,
        });
        const abort = () =>
          reject(new DOMException("The operation was aborted.", "AbortError"));
        if (signal?.aborted) abort();
        signal?.addEventListener("abort", abort, { once: true });
        releases.push(() => resolve(Response.json([])));
      }),
  );
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage: makeSessionStorage(),
  });
  rs.stubGlobal("fetch", fetchFn);

  const client = getAPIClient(true);
  const owner = new AbortController();
  const running = ["t-1", "t-2", "t-3", "t-4"].map((threadId) =>
    client.threads.getHistory(threadId, { signal: owner.signal }),
  );
  const queued = client.threads.search({ limit: 1, signal: owner.signal });
  const settled = Promise.allSettled([...running, queued]);
  await rs.waitFor(() => expect(requests).toHaveLength(4));

  owner.abort();
  const next = client.threads.getHistory("t-next");
  await rs.waitFor(() =>
    expect(requests.map(({ path }) => path)).toContain(
      "/threads/t-next/history",
    ),
  );
  releases.at(-1)?.();
  await expect(next).resolves.toEqual([]);

  for (const outcome of await settled) {
    expect(outcome).toMatchObject({
      status: "rejected",
      reason: { name: "AbortError" },
    });
  }
  expect(
    requests.filter(({ aborted }) => !aborted).map(({ path }) => path),
  ).toEqual([
    "/threads/t-1/history",
    "/threads/t-2/history",
    "/threads/t-3/history",
    "/threads/t-4/history",
    "/threads/t-next/history",
  ]);
});

test("a join aborted during its preflight is not reported as finished", async () => {
  const sessionStorage = makeSessionStorage();
  sessionStorage.setItem("lg:stream:t-left", "r-left");
  const paths: string[] = [];
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage,
  });
  rs.stubGlobal(
    "fetch",
    rs.fn((url: string | URL, init?: RequestInit) => {
      paths.push(new URL(url).pathname);
      return new Promise<Response>((_resolve, reject) => {
        const abort = () =>
          reject(new DOMException("The operation was aborted.", "AbortError"));
        if (init?.signal?.aborted) abort();
        init?.signal?.addEventListener("abort", abort, { once: true });
      });
    }),
  );

  const owner = new AbortController();
  const joined = getAPIClient(true)
    .runs.joinStream("t-left", "r-left", { signal: owner.signal })
    .next();
  await rs.waitFor(() => expect(paths).toHaveLength(1));
  owner.abort();

  await expect(joined).rejects.toMatchObject({ name: "AbortError" });
  expect(paths).toEqual(["/mock/api/threads/t-left/runs/r-left"]);
  expect(sessionStorage.getItem("lg:stream:t-left")).toBe("r-left");
});

test("a stopped run does not retry its stream recovery", async () => {
  const encoder = new TextEncoder();
  const owner = new AbortController();
  let interruptStream!: () => void;
  let recoveryStarted!: () => void;
  const recovery = new Promise<void>((resolve) => {
    recoveryStarted = resolve;
  });
  const requests: string[] = [];
  rs.stubGlobal("window", {
    location: { origin: "http://localhost:2026" },
    sessionStorage: makeSessionStorage(),
  });
  rs.stubGlobal(
    "fetch",
    rs.fn(async (url: string | URL, init?: RequestInit) => {
      requests.push(`${init?.method} ${new URL(url).pathname}`);
      if (init?.method === "POST") {
        return new Response(
          new ReadableStream<Uint8Array>({
            start(controller) {
              controller.enqueue(
                encoder.encode('id: 1-0\nevent: custom\ndata: {"step":1}\n\n'),
              );
              interruptStream = () =>
                controller.error(new TypeError("connection interrupted"));
            },
          }),
          {
            headers: {
              "Content-Type": "text/event-stream",
              Location: "/threads/t-stop/runs/r-stop/stream",
            },
          },
        );
      }
      return new Promise<Response>((_resolve, reject) => {
        const abort = () =>
          reject(new DOMException("The operation was aborted.", "AbortError"));
        if (init?.signal?.aborted) abort();
        init?.signal?.addEventListener("abort", abort, { once: true });
        recoveryStarted();
      });
    }),
  );
  rs.stubGlobal("setTimeout", (callback: () => void) => {
    callback();
    return 0;
  });

  const consumed = (async () => {
    for await (const entry of getAPIClient(true).runs.stream(
      "t-stop",
      "lead_agent",
      { input: { messages: [] }, signal: owner.signal },
    )) {
      if ("id" in entry && entry.id === "1-0") interruptStream();
    }
  })();
  const outcome = expect(consumed).rejects.toMatchObject({
    name: "AbortError",
  });
  await recovery;
  owner.abort();
  await outcome;

  expect(requests).toEqual([
    "POST /mock/api/threads/t-stop/runs/stream",
    "GET /mock/api/threads/t-stop/runs/r-stop/stream",
  ]);
});
