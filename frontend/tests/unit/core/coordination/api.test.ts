import { expect, it, rs } from "@rstest/core";

import { listCoordinationTasks } from "@/core/coordination/api";
import type { TaskSummary } from "@/core/coordination/types";

const fetch = rs.hoisted(() => rs.fn());
rs.mock("@/core/api/fetcher", () => ({ fetch }));
rs.mock("@/core/config", () => ({ getBackendBaseURL: () => "" }));

it("reads paginated coordination tasks from the encoded parent thread route", async () => {
  function task(id: string): TaskSummary {
    return {
      task: {
        id,
        parent_thread_id: "parent / #1",
        parent_run_id: null,
        title: id,
        objective: id,
        status: "queued",
        revision: 1,
        updated_at: "2026-11-01T12:00:00Z",
      },
      assignment: null,
      execution: null,
      waiting_for_input: false,
      authorization_required: false,
    };
  }
  const first = task("first");
  const second = task("second");
  const { signal } = new AbortController();
  fetch
    .mockResolvedValueOnce(
      Response.json({ tasks: [first], limit: 100, total: 101, offset: 0 }),
    )
    .mockResolvedValueOnce(
      Response.json({ tasks: [second], limit: 100, total: 101, offset: 100 }),
    );

  await expect(
    listCoordinationTasks({ parentThreadId: "parent / #1", signal }),
  ).resolves.toEqual([first, second]);
  expect(fetch.mock.calls).toEqual([
    [
      "/api/threads/parent%20%2F%20%231/coordination-tasks?limit=100&offset=0",
      { signal, cache: "no-store" },
    ],
    [
      "/api/threads/parent%20%2F%20%231/coordination-tasks?limit=100&offset=100",
      { signal, cache: "no-store" },
    ],
  ]);
});
