import {
  useInfiniteQuery,
  useIsFetching,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { toast } from "sonner";

import { threadHistoryQueryKey } from "@/core/threads/hooks";
import { runInputsKey } from "@/core/threads/run-inputs";
import { threadTokenUsageQueryKey } from "@/core/threads/token-usage";

import {
  controlSubagentBatch,
  fetchSubagentBatchItemDetail,
  fetchSubagentBatchItems,
  fetchSubagentBatches,
  retrySubagentBatchItem,
} from "./api";
import { isActiveSubagentBatch } from "./types";

export const subagentBatchesKey = (threadId: string) =>
  ["subagent-batches", threadId] as const;
export const subagentBatchItemsKey = (threadId: string, batchId: string) =>
  [...subagentBatchesKey(threadId), batchId, "items"] as const;
export const subagentBatchItemDetailKey = (
  threadId: string,
  batchId: string,
  position: number,
) => [...subagentBatchItemsKey(threadId, batchId), position, "detail"] as const;
const SUBAGENT_BATCH_ITEMS_PAGE_SIZE = 100;
const TERMINAL_ITEM_STATUSES = ["succeeded", "failed", "cancelled"];

export function useSubagentBatches(
  threadId: string,
  options: { enabled?: boolean; polling?: boolean } = {},
) {
  const queryClient = useQueryClient();
  const fetchingUsage = useIsFetching({
    queryKey: threadTokenUsageQueryKey(threadId),
    exact: true,
  });
  const observed = useRef({
    threadId,
    runs: new Set<string>(),
    usage: undefined as string | undefined,
    usageChanged: false,
  });
  const query = useQuery({
    queryKey: subagentBatchesKey(threadId),
    queryFn: () => fetchSubagentBatches(threadId),
    enabled: options.enabled !== false && Boolean(threadId),
    refetchInterval: (query) => {
      if (options.polling === false) return false;
      return query.state.data?.some(isActiveSubagentBatch) ? 2000 : 15000;
    },
    refetchIntervalInBackground: false,
  });
  useEffect(() => {
    if (observed.current.threadId !== threadId) {
      observed.current = {
        threadId,
        runs: new Set<string>(),
        usage: undefined,
        usageChanged: false,
      };
    }
    // Batch items add their tokens to the thread's usage when an attempt
    // ends, with or without a follow-up run: refetch it when the item counts
    // move, not only when a continuation appears.
    const usage = query.data
      ?.map((batch) => `${batch.id}:${JSON.stringify(batch.counts ?? null)}`)
      .join("|");
    if (usage !== undefined && usage !== observed.current.usage) {
      observed.current.usageChanged = observed.current.usage !== undefined;
      observed.current.usage = usage;
    }
    // Let a slow read finish, then refresh once for all changes during it,
    // including a final item that won't be followed by another count change.
    if (observed.current.usageChanged && !fetchingUsage) {
      observed.current.usageChanged = false;
      void queryClient.invalidateQueries({
        queryKey: threadTokenUsageQueryKey(threadId),
      });
    }
    const newRuns =
      query.data?.flatMap((batch) =>
        batch.continuation_run_id &&
        !observed.current.runs.has(batch.continuation_run_id)
          ? [batch.continuation_run_id]
          : [],
      ) ?? [];
    if (!newRuns.length) return;
    for (const runId of newRuns) observed.current.runs.add(runId);
    void queryClient.invalidateQueries({ queryKey: ["thread", threadId] });
    void queryClient.invalidateQueries({ queryKey: runInputsKey(threadId) });
    void queryClient.invalidateQueries({
      queryKey: threadHistoryQueryKey(threadId),
    });
  }, [fetchingUsage, query.data, queryClient, threadId]);
  return query;
}

export function useSubagentBatchItems(
  threadId: string,
  batchId: string,
  options: {
    enabled?: boolean;
    polling?: boolean;
    completionKey?: string;
  } = {},
) {
  const query = useInfiniteQuery({
    queryKey: subagentBatchItemsKey(threadId, batchId),
    queryFn: ({ pageParam }) =>
      fetchSubagentBatchItems(threadId, batchId, {
        offset: pageParam,
        limit: SUBAGENT_BATCH_ITEMS_PAGE_SIZE,
      }),
    initialPageParam: 0,
    getNextPageParam: (lastPage, allPages) =>
      lastPage.length === SUBAGENT_BATCH_ITEMS_PAGE_SIZE
        ? allPages.reduce((total, page) => total + page.length, 0)
        : undefined,
    enabled: options.enabled !== false && Boolean(threadId) && Boolean(batchId),
    // React Query refetches every loaded page, so only poll the first page.
    refetchInterval: (query) => {
      if (options.polling === false) return false;
      return (query.state.data?.pages.length ?? 0) <= 1 ? 3000 : false;
    },
    refetchIntervalInBackground: false,
  });

  const { data, refetch } = query;
  // Wait for Load more to settle before checking the newly loaded rows.
  const canRefresh =
    query.isEnabled &&
    options.polling !== false &&
    data &&
    data.pages.length > 1 &&
    query.fetchStatus === "idle";
  const { completionKey } = options;
  const checkedFinish = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!completionKey) {
      checkedFinish.current = undefined;
      return;
    }
    if (!canRefresh || checkedFinish.current === completionKey) return;

    // A retry can update rows before the summary. Check each finish once,
    // even if the rows are already final or the refresh fails.
    checkedFinish.current = completionKey;
    const unfinished = data.pages.some((page) =>
      page.some((item) => !TERMINAL_ITEM_STATUSES.includes(item.status)),
    );
    if (unfinished) void refetch({ cancelRefetch: false });
  }, [canRefresh, completionKey, data, refetch]);
  return query;
}

export function useSubagentBatchItemDetail(
  threadId: string,
  batchId: string,
  position: number | null,
  options: { enabled?: boolean; polling?: boolean; revision?: string } = {},
) {
  const queryClient = useQueryClient();
  useEffect(() => {
    if (position === null || options.revision === undefined) return;
    // A terminal detail stops polling, but another client can retry the item.
    // Compact-list revisions invalidate this cached detail; disabled dialogs do
    // not refetch until reopened.
    void queryClient.invalidateQueries({
      queryKey: subagentBatchItemDetailKey(threadId, batchId, position),
      exact: true,
    });
  }, [queryClient, threadId, batchId, position, options.revision]);
  return useQuery({
    queryKey:
      position === null
        ? [...subagentBatchItemsKey(threadId, batchId), "detail", "closed"]
        : subagentBatchItemDetailKey(threadId, batchId, position),
    queryFn: () => fetchSubagentBatchItemDetail(threadId, batchId, position!),
    enabled:
      options.enabled !== false &&
      Boolean(threadId) &&
      Boolean(batchId) &&
      position !== null,
    refetchInterval: (query) => {
      if (options.polling === false) return false;
      const status = query.state.data?.status;
      return status && TERMINAL_ITEM_STATUSES.includes(status) ? false : 2000;
    },
    refetchIntervalInBackground: false,
  });
}

export function useControlSubagentBatch(threadId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      batchId,
      action,
    }: {
      batchId: string;
      action: "pause" | "resume" | "cancel";
    }) => controlSubagentBatch(threadId, batchId, action),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: subagentBatchesKey(threadId) }),
    onError: (error: Error) => toast.error(error.message),
  });
}

export function useRetrySubagentBatchItem(threadId: string, batchId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (itemId: string) =>
      retrySubagentBatchItem(threadId, batchId, itemId),
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: subagentBatchesKey(threadId),
      });
      void queryClient.invalidateQueries({
        queryKey: subagentBatchItemsKey(threadId, batchId),
      });
    },
    onError: (error: Error) => toast.error(error.message),
  });
}
