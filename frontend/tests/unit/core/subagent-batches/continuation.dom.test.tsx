import { afterEach, expect, rs, test } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";

import {
  subagentBatchesKey,
  useSubagentBatches,
} from "@/core/subagent-batches/hooks";
import type { SubagentBatch } from "@/core/subagent-batches/types";
import {
  threadHistoryQueryKey,
  useThreadRuns,
  useThreadTokenUsage,
} from "@/core/threads/hooks";
import { runInputsKey } from "@/core/threads/run-inputs";
import { threadTokenUsageQueryKey } from "@/core/threads/token-usage";

const api = rs.hoisted(() => ({
  batches: [] as SubagentBatch[],
  runs: [] as Array<{ run_id: string; status: string }>,
}));
rs.mock("@/core/api", () => ({
  getAPIClient: () => ({ runs: { list: async () => api.runs } }),
}));
rs.mock("@/core/subagent-batches/api", () => ({
  fetchSubagentBatches: async () => api.batches,
  controlSubagentBatch: rs.fn(),
  fetchSubagentBatchItemDetail: rs.fn(),
  fetchSubagentBatchItems: rs.fn(),
  retrySubagentBatchItem: rs.fn(),
}));
const clients: QueryClient[] = [];
afterEach(() => {
  cleanup();
  for (const client of clients.splice(0)) client.clear();
});

test("a newly admitted follow-up is discovered before Run inputs open", async () => {
  api.batches = [];
  api.runs = [];
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  clients.push(client);
  client.setQueryData(runInputsKey("thread"), {
    items: [],
    active_run_id: null,
  });
  const invalidate = rs.spyOn(client, "invalidateQueries");
  const { result, rerender } = renderHook(
    () => ({
      batches: useSubagentBatches("thread", { polling: false }),
      runs: useThreadRuns("thread"),
    }),
    {
      wrapper: ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client }, children),
    },
  );
  await waitFor(() => expect(result.current.runs.data).toEqual([]));
  await waitFor(() => expect(result.current.batches.isSuccess).toBe(true));
  api.runs = [{ run_id: "follow-up", status: "pending" }];
  api.batches = [
    {
      id: "batch",
      status: "completed",
      continuation_status: "dispatched",
      continuation_run_id: "follow-up",
    } as SubagentBatch,
  ];
  await act(async () => {
    await client.invalidateQueries({ queryKey: subagentBatchesKey("thread") });
  });
  await waitFor(() => expect(result.current.runs.data).toEqual(api.runs));
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: threadHistoryQueryKey("thread"),
  });
  expect(invalidate).toHaveBeenCalledWith({ queryKey: runInputsKey("thread") });
  const calls = invalidate.mock.calls.length;
  rerender();
  expect(invalidate.mock.calls).toHaveLength(calls);
  expect(client.getQueryData(runInputsKey("thread"))).toEqual({
    items: [],
    active_run_id: null,
  });
});

test("thread usage is refetched when batch items finish without a follow-up", async () => {
  const counts = (succeeded: number, running: number) => ({
    pending: 0,
    queued: 0,
    leased: 0,
    running,
    succeeded,
    failed: 0,
    cancelled: 0,
  });
  api.batches = [
    { id: "batch", status: "running", counts: counts(0, 2) } as SubagentBatch,
  ];
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  clients.push(client);
  const invalidate = rs.spyOn(client, "invalidateQueries");
  const { result, rerender } = renderHook(
    () => useSubagentBatches("thread", { polling: false }),
    {
      wrapper: ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client }, children),
    },
  );
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  const usageKey = { queryKey: threadTokenUsageQueryKey("thread") };
  // The first load is what the usage query already reflects.
  expect(invalidate).not.toHaveBeenCalledWith(usageKey);

  api.batches = [
    { id: "batch", status: "completed", counts: counts(2, 0) } as SubagentBatch,
  ];
  await act(async () => {
    await client.invalidateQueries({ queryKey: subagentBatchesKey("thread") });
  });
  await waitFor(() => expect(invalidate).toHaveBeenCalledWith(usageKey));
  const calls = invalidate.mock.calls.length;
  rerender();
  expect(invalidate.mock.calls).toHaveLength(calls);
});

test.each(["live", "idle", "error", "handoff", "disconnected", "idle stall"])(
  "batch progress coalesces usage reads during %s",
  async (mode) => {
    const client = new QueryClient();
    clients.push(client);
    const batch = (succeeded: number) =>
      ({
        id: "batch",
        status: succeeded === 3 ? "completed" : "running",
        counts: { succeeded, running: 3 - succeeded },
      }) as SubagentBatch;
    api.batches = [batch(0)];
    const reads: {
      signal: AbortSignal;
      finish: (total: number | null) => void;
    }[] = [];
    rs.stubGlobal(
      "fetch",
      async (_input: RequestInfo | URL, init: RequestInit) =>
        new Promise<Response>((resolve) => {
          reads.push({
            signal: init.signal!,
            finish: (total_tokens) =>
              resolve(
                total_tokens === null
                  ? new Response(null, { status: 503 })
                  : Response.json({ thread_id: "thread", total_tokens }),
              ),
          });
        }),
    );
    rs.useFakeTimers({
      toFake: [
        "Date",
        "setTimeout",
        "clearTimeout",
        "setInterval",
        "clearInterval",
      ],
    });
    const advance = async (ms = 10) => {
      await act(async () => {
        await rs.advanceTimersByTimeAsync(ms);
      });
    };
    try {
      const { result, rerender } = renderHook(
        (activeRunId: string) => {
          useSubagentBatches("thread", { polling: false });
          return useThreadTokenUsage("thread", {
            active: !mode.startsWith("idle") && !!activeRunId,
            awaitingStatus: !activeRunId,
            activeRunId: activeRunId || undefined,
          });
        },
        {
          initialProps: "run-a",
          wrapper: ({ children }: { children: ReactNode }) =>
            createElement(QueryClientProvider, { client }, children),
        },
      );
      const progress = async (done: number) => {
        api.batches = [batch(done)];
        await act(async () => {
          await client.invalidateQueries({
            queryKey: subagentBatchesKey("thread"),
          });
        });
        await advance();
        expect(client.getQueryData(subagentBatchesKey("thread"))).toEqual(
          api.batches,
        );
      };
      const expectHeader = async (total: number) => {
        await advance();
        expect(result.current.headerUsage?.totalTokens).toBe(total);
      };
      reads[0]!.finish(70);
      await expectHeader(70);
      await progress(1);
      expect(reads).toHaveLength(2);
      await progress(2);
      await progress(3);
      expect(reads[1]!.signal.aborted).toBe(false);
      if (mode === "idle stall") {
        await advance(44000);
        expect(reads[1]!.signal.aborted).toBe(false);
        await advance(1100);
        expect(reads[1]!.signal.aborted).toBe(true);
        reads[1]!.finish(999);
        await expectHeader(70);
      } else if (mode === "handoff" || mode === "disconnected") {
        rerender(mode === "handoff" ? "run-b" : "");
        await advance();
        expect(reads[1]!.signal.aborted).toBe(true);
        reads[1]!.finish(999);
        await expectHeader(70);
      } else if (mode === "error") {
        reads[1]!.finish(null);
        await advance();
        expect(result.current.headerUsage).toBeNull();
      } else {
        reads[1]!.finish(160);
        await expectHeader(160);
      }
      expect(reads).toHaveLength(3);
      expect(reads[2]!.signal.aborted).toBe(false);
      reads[2]!.finish(195);
      await expectHeader(195);
      expect(reads).toHaveLength(3);
    } finally {
      rs.useRealTimers();
      rs.unstubAllGlobals();
    }
  },
);
