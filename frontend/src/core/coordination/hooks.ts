"use client";

import { useQuery } from "@tanstack/react-query";
import { useContext } from "react";

import { GatewayApiError } from "@/core/api/errors";
import { AuthQueryScopeContext } from "@/core/auth/query-scope";
import { isStaticWebsiteOnly } from "@/core/static-mode";

import {
  getCoordinationTask,
  getCoordinationTaskByThread,
  listCoordinationTasks,
} from "./api";
import type { TaskSummary } from "./types";

export const COORDINATION_TASKS_QUERY_KEY = ["coordination-tasks"] as const;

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
    refetchInterval: ({ state }) =>
      streamActive && state.data?.execution?.status !== "admitting"
        ? false
        : pollWhileRunning(state.data ? [state.data] : []),
  });
}

export function useCoordinationTaskByThread(threadId?: string) {
  const account = useContext(AuthQueryScopeContext);
  return useQuery({
    queryKey: [...COORDINATION_TASKS_QUERY_KEY, account, "worker", threadId],
    queryFn: ({ signal }) => getCoordinationTaskByThread(threadId!, signal),
    enabled: enabled(threadId),
    retry,
  });
}
