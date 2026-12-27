import { fetch } from "../api/fetcher";
import { getBackendBaseURL } from "../config";

import { eventsToSteps, type StepScope, type SubtaskStep } from "./steps";

/** Default per-request page size; matches the events endpoint's default. */
const SUBTASK_STEPS_PAGE_SIZE = 500;
/** Safety bound on pagination so a misbehaving cursor can't loop forever. */
const SUBTASK_STEPS_MAX_PAGES = 100;

type FetchedEvent = Parameters<typeof eventsToSteps>[0][number] & {
  seq?: number;
};

/**
 * Fetch a subtask's persisted step history for a historical run (#3779).
 *
 * Scoped server-side to this `taskId` (and to `subagent.step` events) and paged
 * forward with an `after_seq` cursor until a short page or a page that fails to
 * advance the cursor, so the run-wide event limit can never truncate a
 * subagent's step timeline — even for long runs or runs with several subagents.
 * Used by the subtask card to backfill steps on expand when the live SSE steps
 * are gone (e.g. after a page reload).
 */
export async function fetchSubtaskSteps(
  threadId: string,
  runId: string,
  taskId: string,
  options: (StepScope & { pageSize?: number }) | number = {},
): Promise<SubtaskStep[]> {
  const scope = typeof options === "number" ? { pageSize: options } : options;
  const {
    dispatchMessageId,
    allowLegacy = !dispatchMessageId,
    pageSize = SUBTASK_STEPS_PAGE_SIZE,
  } = scope;
  if (!dispatchMessageId && !allowLegacy) return [];
  const base = `${getBackendBaseURL()}/api/threads/${encodeURIComponent(
    threadId,
  )}/runs/${encodeURIComponent(runId)}/events`;

  const rows = await readStepEvents(base, taskId, pageSize, dispatchMessageId);
  // A scoped read cannot match pre-upgrade rows. Only a complete, unique
  // run/call pair can fall back to the old query.
  const events =
    dispatchMessageId && allowLegacy && !rows.length
      ? await readStepEvents(base, taskId, pageSize)
      : rows;
  return eventsToSteps(events, taskId, scope);
}

async function readStepEvents(
  base: string,
  taskId: string,
  pageSize: number,
  dispatchId?: string,
) {
  const events: FetchedEvent[] = [];
  let afterSeq: number | undefined;

  for (let page = 0; page < SUBTASK_STEPS_MAX_PAGES; page++) {
    const params = new URLSearchParams({
      event_types: "subagent.step",
      task_id: taskId,
      limit: String(pageSize),
    });
    if (dispatchId) params.set("dispatch_message_id", dispatchId);
    if (afterSeq !== undefined) {
      params.set("after_seq", String(afterSeq));
    }

    const res = await fetch(`${base}?${params.toString()}`);
    if (dispatchId && page === 0 && res.status === 501) return [];
    if (!res.ok) {
      throw new Error(`Failed to fetch subtask steps: ${res.status}`);
    }
    const batch = (await res.json()) as FetchedEvent[];

    if (batch.length < pageSize) {
      events.push(...batch);
      break;
    }
    const lastSeq = batch[batch.length - 1]?.seq;
    if (lastSeq === undefined) {
      events.push(...batch);
      break; // can't advance the cursor; stop rather than refetch page 0 forever
    }
    if (afterSeq !== undefined && lastSeq <= afterSeq) {
      // The store contract is `seq > after_seq`, so a full page whose last seq
      // fails to advance the cursor is stale or malformed. Drop that page and
      // return the pages already accumulated, matching the missing-`seq`
      // fallback above: the expand-backfill caller swallows a rejection and
      // resets its one-shot guard, so throwing here would render an empty card
      // and replay the same futile requests on every expand. `mergeSteps`
      // dedupes by `message_index`, so the retained prefix stays correct.
      break;
    }

    events.push(...batch);
    afterSeq = lastSeq;
  }

  return events;
}
