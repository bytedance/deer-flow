import { throwGatewayApiError } from "@/core/api/errors";
import { fetch } from "@/core/api/fetcher";
import { getBackendBaseURL } from "@/core/config";

import type { TaskPage, TaskRecord, TaskSummary } from "./types";

function tasksUrl(path = "") {
  return `${getBackendBaseURL()}/api/coordination/tasks${path}`;
}

function taskUrl(taskId: string, suffix = "") {
  return tasksUrl(`/${encodeURIComponent(taskId)}${suffix}`);
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, { cache: "no-store", ...init });
  if (!response.ok) {
    await throwGatewayApiError(response, "Background task request failed");
  }
  return response.json();
}

function post(body: unknown): RequestInit {
  return {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
}

export async function listCoordinationTasks({
  parentThreadId,
  signal,
}: {
  parentThreadId: string;
  signal?: AbortSignal;
}) {
  const tasks = new Map<string, TaskSummary>();
  const url = `${getBackendBaseURL()}/api/threads/${encodeURIComponent(parentThreadId)}/coordination-tasks`;
  const params = new URLSearchParams({ limit: "100" });
  let offset = 0;
  while (true) {
    params.set("offset", String(offset));
    const page = await request<TaskPage>(`${url}?${params}`, { signal });
    for (const item of page.tasks) tasks.set(item.task.id, item);
    offset += page.limit;
    if (offset >= page.total || page.tasks.length === 0)
      return [...tasks.values()];
  }
}

export function getCoordinationTask(taskId: string, signal?: AbortSignal) {
  return request<TaskSummary>(taskUrl(taskId), { signal });
}

export function authorizeCoordinationTask(taskId: string) {
  return request<TaskSummary>(taskUrl(taskId, "/authorization"), {
    method: "PUT",
  });
}

export function getCoordinationTaskByThread(
  workerThreadId: string,
  signal?: AbortSignal,
) {
  return request<TaskSummary>(
    tasksUrl(`/by-thread/${encodeURIComponent(workerThreadId)}`),
    { signal },
  );
}

export async function listWorkerTaskInputs(
  taskId: string,
  latestSequence: number,
  signal?: AbortSignal,
) {
  // Match the thread input window without walking the worker's entire inbox.
  const after = Math.max(0, latestSequence - 32);
  const rows = await request<
    Array<{
      sequence: number;
      source: string;
      content: string;
      status: "pending" | "admitted" | "not_admitted";
    }>
  >(taskUrl(taskId, `/inputs?after=${after}&limit=32`), { signal });
  // The thread endpoint already supplies run_input receipts.
  return rows.filter(
    (row) => row.source === "task_api" && row.status !== "admitted",
  );
}

export function submitCoordinationInput(
  taskId: string,
  { requestId, content }: { requestId: string; content: string },
) {
  return request<{ sequence: number }>(
    taskUrl(taskId, "/inputs"),
    post({ request_id: requestId, content }),
  );
}

export function resumeCoordinationTask(
  taskId: string,
  {
    requestId,
    value,
    expectedExecutionId,
    expectedInterruptId,
  }: {
    requestId: string;
    value: string | Record<string, unknown>;
    expectedExecutionId: string;
    expectedInterruptId?: string;
  },
) {
  return request<TaskSummary>(
    taskUrl(taskId, "/resume"),
    post({
      request_id: requestId,
      value,
      expected_execution_id: expectedExecutionId,
      ...(expectedInterruptId
        ? { expected_interrupt_id: expectedInterruptId }
        : {}),
    }),
  );
}

export function cancelCoordinationTask(
  taskId: string,
  expectedRevision: number,
) {
  return request<TaskRecord>(
    taskUrl(taskId, "/cancel"),
    post({ expected_revision: expectedRevision }),
  );
}

export function coordinationArtifactUrl(taskId: string, artifactId: string) {
  return taskUrl(taskId, `/artifacts/${encodeURIComponent(artifactId)}`);
}
