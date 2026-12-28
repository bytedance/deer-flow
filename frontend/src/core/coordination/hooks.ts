"use client";

import {
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { useContext } from "react";

import { GatewayApiError } from "@/core/api/errors";
import { AuthQueryScopeContext } from "@/core/auth/query-scope";
import { isStaticWebsiteOnly } from "@/core/static-mode";
import { threadHistoryQueryKey } from "@/core/threads/hooks";

import {
  getCoordinationTask,
  getCoordinationTaskByThread,
  listCoordinationTasks,
  listWorkerTaskInputs,
} from "./api";
import type { TaskSummary } from "./types";

export const COORDINATION_TASKS_QUERY_KEY = ["coordination-tasks"] as const;

export function invalidateWorkerThreadQueries(
  queryClient: QueryClient,
  threadId: string,
) {
  void queryClient.invalidateQueries({ queryKey: ["thread", threadId] });
  void queryClient.invalidateQueries({
    queryKey: ["thread", "metadata", threadId],
  });
  void queryClient.invalidateQueries({
    queryKey: threadHistoryQueryKey(threadId),
  });
}

export function needsAttention(item: TaskSummary) {
  return (
    item.authorization_required ||
    item.waiting_for_input ||
    ["queued", "running", "cancelling"].includes(item.task.status)
  );
}

function pollWhileRunning(items: TaskSummary[]) {
  return items.some(
    ({ task, waiting_for_input, authorization_required }) =>
      !waiting_for_input &&
      !authorization_required &&
      ["queued", "running", "cancelling"].includes(task.status),
  )
    ? 2500
    : false;
}

function pollWorker(item: TaskSummary | undefined, streamActive: boolean) {
  if (streamActive && item?.execution?.status !== "admitting") return false;
  return pollWhileRunning(item ? [item] : []);
}

function enabled(id: string | null | undefined) {
  return Boolean(id) && !isStaticWebsiteOnly();
}

function retry(count: number, error: Error) {
  return (
    !(
      error instanceof GatewayApiError && [403, 404, 503].includes(error.status)
    ) && count < 2
  );
}

export function useThreadCoordinationTasks(threadId?: string) {
  const account = useContext(AuthQueryScopeContext);
  return useQuery({
    queryKey: [...COORDINATION_TASKS_QUERY_KEY, account, "parent", threadId],
    queryFn: ({ signal }) =>
      listCoordinationTasks({ parentThreadId: threadId!, signal }),
    enabled: enabled(threadId),
    retry,
    refetchInterval: ({ state }) => pollWhileRunning(state.data ?? []),
  });
}

export function useCoordinationTask(
  taskId: string | null,
  streamActive = false,
) {
  const account = useContext(AuthQueryScopeContext);
  return useQuery({
    queryKey: [...COORDINATION_TASKS_QUERY_KEY, account, "task", taskId],
    queryFn: ({ signal }) => getCoordinationTask(taskId!, signal),
    enabled: enabled(taskId),
    retry,
    refetchInterval: ({ state }) => pollWorker(state.data, streamActive),
  });
}

// An accepted input can outlive a temporary 503 on either worker read.
// Use React Query's bounded backoff, without retrying the submission.
function retryWorkerRead(count: number, error: Error) {
  return error instanceof GatewayApiError && error.status === 503
    ? count < 2
    : retry(count, error);
}

export function useWorkerTaskInputs(item?: TaskSummary) {
  const account = useContext(AuthQueryScopeContext);
  const task = item?.task;
  const latest = task?.latest_input_seq ?? 0;
  const taskId = task?.id;
  return useQuery({
    queryKey: [
      ...COORDINATION_TASKS_QUERY_KEY,
      account,
      "inputs",
      taskId,
      latest,
      task?.status,
      item?.execution?.run_id,
    ],
    queryFn: ({ signal }) => listWorkerTaskInputs(taskId!, latest, signal),
    enabled:
      enabled(taskId) &&
      latest > 0 &&
      task?.status !== "cancelled" &&
      task?.status !== "cancelling",
    retry: retryWorkerRead,
    refetchInterval: ({ state }) =>
      state.status !== "error" &&
      state.data?.some((row) => row.status === "pending")
        ? 5000
        : false,
  });
}

type WorkerSummary = TaskSummary & { acceptedSequence?: number };

export function useCoordinationTaskByThread(threadId?: string) {
  const account = useContext(AuthQueryScopeContext);
  const client = useQueryClient();
  const queryKey = [
    ...COORDINATION_TASKS_QUERY_KEY,
    account,
    "worker",
    threadId,
  ];
  const query = useQuery<WorkerSummary>({
    queryKey,
    queryFn: async ({ signal }) => {
      const item = await getCoordinationTaskByThread(threadId!, signal);
      const cached = client.getQueryData<WorkerSummary>(queryKey);
      if (
        cached?.task.id === item.task.id &&
        (cached.acceptedSequence ?? 0) > (item.task.latest_input_seq ?? 0)
      ) {
        throw new Error(
          "Worker summary has not reached the accepted input yet",
        );
      }
      return item;
    },
    enabled: enabled(threadId),
    retry: retryWorkerRead,
    // An active run stream does not announce inputs queued from another client.
    refetchInterval: ({ state }) =>
      state.status !== "error" && state.data
        ? pollWhileRunning([state.data])
        : false,
  });
  function expectInput(taskId: string, sequence: number) {
    // Keep the target with this account and thread across remounts. A
    // successful read replaces it, even when the old worker was settled.
    client.setQueryData<WorkerSummary>(queryKey, (cached) => {
      if (
        cached?.task.id !== taskId ||
        sequence <= (cached.task.latest_input_seq ?? 0)
      )
        return undefined;
      return {
        ...cached,
        acceptedSequence: Math.max(sequence, cached.acceptedSequence ?? 0),
      };
    });
  }
  return {
    data: query.data,
    error: query.error,
    refetch: query.refetch,
    expectInput,
  };
}
