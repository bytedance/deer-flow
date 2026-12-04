import { type TaskSummary } from "./types";

export const WORKER_REFERENCES_KWARG = "worker_references";
export const MAX_WORKER_REFERENCES = 8;
const MAX_WORKER_TITLE_LENGTH = 120;

export type WorkerReference = {
  taskId: string;
  title: string;
  workerThreadId?: string;
};

export type WorkerReferencePayload = {
  task_id: string;
  title: string;
  worker_thread_id?: string;
};

export function workerDisplayTitle(
  item: TaskSummary,
  fallback: string,
): string {
  const title = (item.task.title ?? item.task.objective)
    .replace(/\s+/g, " ")
    .trim();
  return (
    Array.from(title).slice(0, MAX_WORKER_TITLE_LENGTH).join("") || fallback
  );
}

export function buildWorkerReferenceMetadata(
  references: readonly WorkerReference[],
): WorkerReferencePayload[] {
  const seen = new Set<string>();
  const result: WorkerReferencePayload[] = [];
  for (const reference of references) {
    if (
      !reference.taskId ||
      reference.taskId.length > 128 ||
      seen.has(reference.taskId)
    )
      continue;
    seen.add(reference.taskId);
    result.push({
      task_id: reference.taskId,
      title: reference.title,
      ...(reference.workerThreadId
        ? { worker_thread_id: reference.workerThreadId }
        : {}),
    });
    if (result.length === MAX_WORKER_REFERENCES) break;
  }
  return result;
}

export function readWorkerReferences(
  additionalKwargs: Record<string, unknown> | undefined,
): WorkerReference[] {
  const raw = additionalKwargs?.[WORKER_REFERENCES_KWARG];
  if (!Array.isArray(raw)) return [];
  const seen = new Set<string>();
  const references: WorkerReference[] = [];
  for (const entry of raw) {
    if (typeof entry !== "object" || entry === null || Array.isArray(entry))
      continue;
    const { task_id, title, worker_thread_id } = entry as Record<
      string,
      unknown
    >;
    if (
      typeof task_id !== "string" ||
      !task_id ||
      task_id.length > 128 ||
      seen.has(task_id)
    )
      continue;
    seen.add(task_id);
    references.push({
      taskId: task_id,
      title: typeof title === "string" ? title : "",
      ...(typeof worker_thread_id === "string" && worker_thread_id
        ? { workerThreadId: worker_thread_id }
        : {}),
    });
    if (references.length === MAX_WORKER_REFERENCES) break;
  }
  return references;
}
