import type { Message } from "@langchain/langgraph-sdk";
import { afterEach, expect, rs, test } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";

import { useThreadHistory } from "@/core/threads/hooks";

function createDeferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });
  return function Wrapper({ children }: PropsWithChildren) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
  };
}

function requestUrl(input: RequestInfo | URL): string {
  if (typeof input === "string") {
    return input;
  }
  return input instanceof URL ? input.toString() : input.url;
}

const originalFetch = globalThis.fetch;

afterEach(() => {
  cleanup();
  globalThis.fetch = originalFetch;
});

test("keeps archived message before newer journal message when archive resolves first", async () => {
  const archiveDeferred = createDeferred<Response>();
  const journalDeferred = createDeferred<Response>();

  globalThis.fetch = rs.fn((input: RequestInfo | URL) => {
    const url = requestUrl(input);
    if (url.includes("/message-archive")) {
      return archiveDeferred.promise;
    }
    if (url.includes("/messages/page")) {
      return journalDeferred.promise;
    }
    return Promise.reject(new Error(`Unexpected fetch URL: ${url}`));
  }) as typeof fetch;

  const { result } = renderHook(() => useThreadHistory("thread-race-1"), {
    wrapper: makeWrapper(),
  });

  await act(async () => {
    archiveDeferred.resolve(
      jsonResponse({
        data: [
          {
            id: "archived-1",
            type: "human",
            content: "old archived prompt",
          } satisfies Message,
        ],
        has_more: false,
      }),
    );
  });

  await act(async () => {
    journalDeferred.resolve(
      jsonResponse({
        data: [
          {
            seq: 20,
            run_id: "run-2",
            event_type: "user.input",
            content: {
              id: "journal-1",
              type: "human",
              content: "newer journal prompt",
            },
          },
        ],
        has_more: false,
        next_before_seq: null,
      }),
    );
  });

  await waitFor(() => {
    expect(result.current.messages.map((message) => message.id)).toEqual([
      "archived-1",
      "journal-1",
    ]);
  });
});

test("keeps archived message before newer journal message when journal resolves first", async () => {
  const archiveDeferred = createDeferred<Response>();
  const journalDeferred = createDeferred<Response>();

  globalThis.fetch = rs.fn((input: RequestInfo | URL) => {
    const url = requestUrl(input);
    if (url.includes("/message-archive")) {
      return archiveDeferred.promise;
    }
    if (url.includes("/messages/page")) {
      return journalDeferred.promise;
    }
    return Promise.reject(new Error(`Unexpected fetch URL: ${url}`));
  }) as typeof fetch;

  const { result } = renderHook(() => useThreadHistory("thread-race-2"), {
    wrapper: makeWrapper(),
  });

  await act(async () => {
    journalDeferred.resolve(
      jsonResponse({
        data: [
          {
            seq: 20,
            run_id: "run-2",
            event_type: "user.input",
            content: {
              id: "journal-1",
              type: "human",
              content: "newer journal prompt",
            },
          },
        ],
        has_more: false,
        next_before_seq: null,
      }),
    );
  });

  await waitFor(() => {
    expect(result.current.messages.map((message) => message.id)).toEqual([
      "journal-1",
    ]);
  });

  await act(async () => {
    archiveDeferred.resolve(
      jsonResponse({
        data: [
          {
            id: "archived-1",
            type: "human",
            content: "old archived prompt",
          } satisfies Message,
        ],
        has_more: false,
      }),
    );
  });

  await waitFor(() => {
    expect(result.current.messages.map((message) => message.id)).toEqual([
      "archived-1",
      "journal-1",
    ]);
  });
});

test("waits for paginated journal history to finish before prepending non-overlapping archive messages", async () => {
  globalThis.fetch = rs.fn((input: RequestInfo | URL) => {
    const url = requestUrl(input);
    if (url.includes("/message-archive")) {
      return Promise.resolve(
        jsonResponse({
          data: [
            { id: "m-1", type: "human", content: "earliest archived" },
            { id: "m-2", type: "ai", content: "archived duplicate" },
          ],
          has_more: false,
        }),
      );
    }
    if (url.includes("before_seq=3")) {
      return Promise.resolve(
        jsonResponse({
          data: [
            {
              seq: 2,
              run_id: "run-1",
              event_type: "llm.ai.response",
              content: { id: "m-2", type: "ai", content: "canonical journal" },
            },
          ],
          has_more: false,
          next_before_seq: null,
        }),
      );
    }
    if (url.includes("/messages/page")) {
      return Promise.resolve(
        jsonResponse({
          data: [
            {
              seq: 3,
              run_id: "run-2",
              event_type: "human",
              content: { id: "m-3", type: "human", content: "latest page" },
            },
          ],
          has_more: true,
          next_before_seq: 3,
        }),
      );
    }
    return Promise.reject(new Error(`Unexpected fetch URL: ${url}`));
  }) as typeof fetch;

  const { result } = renderHook(() => useThreadHistory("thread-paged"), {
    wrapper: makeWrapper(),
  });

  await waitFor(() => {
    expect(result.current.hasMore).toBe(true);
    expect(result.current.messages.map((message) => message.id)).toEqual([
      "m-3",
    ]);
  });

  await act(async () => {
    await result.current.loadMore();
  });

  await waitFor(() => {
    expect(result.current.hasMore).toBe(false);
    expect(result.current.messages.map((message) => message.id)).toEqual([
      "m-1",
      "m-2",
      "m-3",
    ]);
    expect(result.current.messages[1]?.content).toBe("canonical journal");
  });
});

test("gracefully ignores missing archive endpoint without failing thread history", async () => {
  globalThis.fetch = rs.fn((input: RequestInfo | URL) => {
    const url = requestUrl(input);
    if (url.includes("/message-archive")) {
      return Promise.resolve(jsonResponse({ detail: "Not Found" }, 404));
    }
    if (url.includes("/messages/page")) {
      return Promise.resolve(
        jsonResponse({
          data: [
            {
              seq: 1,
              run_id: "run-1",
              event_type: "user.input",
              content: { id: "m-1", type: "human", content: "hello" },
            },
          ],
          has_more: false,
          next_before_seq: null,
        }),
      );
    }
    return Promise.reject(new Error(`Unexpected fetch URL: ${url}`));
  }) as typeof fetch;

  const { result } = renderHook(() => useThreadHistory("thread-404"), {
    wrapper: makeWrapper(),
  });

  await waitFor(() => {
    expect(result.current.messages.map((message) => message.id)).toEqual([
      "m-1",
    ]);
  });
});

test("filters pending superseded runs out of archived history while keeping unjournaled legacy messages", async () => {
  globalThis.fetch = rs.fn((input: RequestInfo | URL) => {
    const url = requestUrl(input);
    if (url.includes("/message-archive")) {
      return Promise.resolve(
        jsonResponse({
          data: [
            {
              id: "legacy-1",
              type: "human",
              content: "genuinely unjournaled turn",
            },
            {
              id: "superseded-ai-1",
              type: "ai",
              content: "replaced step 1",
              run_id: "run-old",
            },
            {
              id: "superseded-tool-1",
              type: "tool",
              content: "replaced tool 1",
              tool_call_id: "tc-1",
              run_id: "run-old",
            },
          ],
          has_more: false,
        }),
      );
    }
    if (url.includes("/messages/page")) {
      return Promise.resolve(
        jsonResponse({
          data: [
            {
              seq: 10,
              run_id: "run-new",
              event_type: "user.input",
              content: { id: "prompt-1", type: "human", content: "prompt" },
            },
            {
              seq: 11,
              run_id: "run-new",
              event_type: "llm.ai.response",
              content: {
                id: "regen-answer",
                type: "ai",
                content: "regenerated answer",
              },
            },
          ],
          has_more: false,
          next_before_seq: null,
        }),
      );
    }
    return Promise.reject(new Error(`Unexpected fetch URL: ${url}`));
  }) as typeof fetch;

  const { result } = renderHook(
    () =>
      useThreadHistory("thread-superseded-archive", {
        pendingSupersededRunIds: new Set(["run-old"]),
      }),
    { wrapper: makeWrapper() },
  );

  await waitFor(() => {
    expect(result.current.messages.map((message) => message.id)).toEqual([
      "legacy-1",
      "prompt-1",
      "regen-answer",
    ]);
  });
});

test("keeps an archive-only reply directly after its shared journaled prompt on reload", async () => {
  const archiveDeferred = createDeferred<Response>();
  const journalDeferred = createDeferred<Response>();

  globalThis.fetch = rs.fn((input: RequestInfo | URL) => {
    const url = requestUrl(input);
    if (url.includes("/message-archive")) {
      return archiveDeferred.promise;
    }
    if (url.includes("/messages/page")) {
      return journalDeferred.promise;
    }
    return Promise.reject(new Error(`Unexpected fetch URL: ${url}`));
  }) as typeof fetch;

  const { result } = renderHook(
    () => useThreadHistory("thread-partial-journal"),
    { wrapper: makeWrapper() },
  );

  await act(async () => {
    archiveDeferred.resolve(
      jsonResponse({
        data: [
          { id: "prompt-1", type: "human", content: "archived prompt 1" },
          { id: "reply-1", type: "ai", content: "archived reply 1" },
        ],
        has_more: false,
      }),
    );
  });

  await act(async () => {
    journalDeferred.resolve(
      jsonResponse({
        data: [
          {
            seq: 1,
            run_id: "run-1",
            event_type: "user.input",
            content: {
              id: "prompt-1",
              type: "human",
              content: "canonical prompt 1",
            },
          },
          {
            seq: 2,
            run_id: "run-2",
            event_type: "user.input",
            content: {
              id: "prompt-2",
              type: "human",
              content: "canonical prompt 2",
            },
          },
          {
            seq: 3,
            run_id: "run-2",
            event_type: "llm.ai.response",
            content: {
              id: "reply-2",
              type: "ai",
              content: "canonical reply 2",
            },
          },
        ],
        has_more: false,
        next_before_seq: null,
      }),
    );
  });

  await waitFor(() => {
    expect(result.current.messages.map((message) => message.id)).toEqual([
      "prompt-1",
      "reply-1",
      "prompt-2",
      "reply-2",
    ]);
    expect(result.current.messages[0]?.content).toBe("canonical prompt 1");
  });
});
