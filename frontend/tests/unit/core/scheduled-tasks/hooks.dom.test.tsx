import { afterEach, describe, expect, it, rs } from "@rstest/core";
import {
  QueryClient,
  QueryClientProvider,
  type Query,
} from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";

rs.mock("@/core/scheduled-tasks/api", () => ({
  fetchScheduledTask: rs.fn(),
  fetchScheduledTasks: rs.fn(),
  triggerScheduledTask: rs.fn(),
}));

import { GatewayApiError, parseGatewayApiError } from "@/core/api/errors";
import { I18nProvider } from "@/core/i18n/context";
import {
  fetchScheduledTask,
  fetchScheduledTasks,
  triggerScheduledTask,
} from "@/core/scheduled-tasks/api";
import {
  IDLE_POLL_MS,
  useScheduledTask,
  useScheduledTasks,
  useTriggerScheduledTask,
} from "@/core/scheduled-tasks/hooks";
import type { ScheduledTask } from "@/core/scheduled-tasks/types";

const fetchTask = rs.mocked(fetchScheduledTask);
const fetchTasks = rs.mocked(fetchScheduledTasks);
const clients: QueryClient[] = [];

function setup() {
  // No default retry override: the hook's own retry policy is under test.
  const client = new QueryClient();
  clients.push(client);
  const wrapper = ({ children }: PropsWithChildren) => (
    <QueryClientProvider client={client}>
      <I18nProvider initialLocale="en-US">{children}</I18nProvider>
    </QueryClientProvider>
  );
  return { client, wrapper };
}

const TASK = {
  id: "task-1",
  status: "enabled",
  active_run_status: null,
} as unknown as ScheduledTask;

function refetchIntervalOf(client: QueryClient, id: string) {
  const query = client
    .getQueryCache()
    .find({ queryKey: ["scheduled-tasks", "task", id] });
  const option = (
    query?.options as
      | {
          refetchInterval?:
            | number
            | false
            | ((query: Query<ScheduledTask, Error, ScheduledTask>) => unknown);
        }
      | undefined
  )?.refetchInterval;
  return typeof option === "function"
    ? option(query as unknown as Query<ScheduledTask, Error, ScheduledTask>)
    : option;
}

afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  fetchTask.mockReset();
  fetchTasks.mockReset();
});

describe("useScheduledTask", () => {
  it("treats a 404 as final: error with code task_not_found, no retry", async () => {
    fetchTask.mockRejectedValue(
      parseGatewayApiError(
        {
          detail: {
            code: "task_not_found",
            message: "Scheduled task not found",
          },
        },
        404,
        "fallback",
      ),
    );
    const { client, wrapper } = setup();
    const { result } = renderHook(() => useScheduledTask("task-1"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toBeInstanceOf(GatewayApiError);
    expect((result.current.error as GatewayApiError).code).toBe(
      "task_not_found",
    );
    expect(fetchTask).toHaveBeenCalledTimes(1);
    expect(refetchIntervalOf(client, "task-1")).toBe(false);
  });

  it("does not poll while the consumer is off screen", async () => {
    fetchTask.mockResolvedValue({
      ...TASK,
      active_run_status: "running",
    } as ScheduledTask);
    const { client, wrapper } = setup();
    const { result } = renderHook(
      () => useScheduledTask("task-1", { live: false }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(refetchIntervalOf(client, "task-1")).toBe(false);
  });

  it("polls fast while a run is active, and refetches when it comes into view", async () => {
    fetchTask.mockResolvedValue({
      ...TASK,
      active_run_status: "running",
    } as ScheduledTask);
    const { client, wrapper } = setup();
    const { result, rerender } = renderHook(
      ({ live }) => useScheduledTask("task-1", { live, initialData: TASK }),
      { wrapper, initialProps: { live: false } },
    );
    await waitFor(() => expect(fetchTask).toHaveBeenCalledTimes(1));
    rerender({ live: true });
    await waitFor(() => expect(fetchTask).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(result.current.data?.active_run_status).toBe("running"),
    );
    expect(refetchIntervalOf(client, "task-1")).toBe(3000);
  });

  it("shares one request between consumers of the same task", async () => {
    fetchTask.mockResolvedValue(TASK);
    const { wrapper } = setup();
    const { result } = renderHook(
      () => [useScheduledTask("task-1"), useScheduledTask("task-1")] as const,
      { wrapper },
    );
    await waitFor(() => expect(result.current[1].isSuccess).toBe(true));
    expect(fetchTask).toHaveBeenCalledTimes(1);
  });
});

it("refreshes the sidebar immediately after Run once now launches an occurrence", async () => {
  const { client, wrapper } = setup();
  const sidebarKey = ["threads", "searchInfinite", { archived: false }];
  client.setQueryData(sidebarKey, { pages: [], pageParams: [] });
  const { result } = renderHook(() => useTriggerScheduledTask(), { wrapper });
  rs.mocked(triggerScheduledTask).mockResolvedValue({
    id: "task-1",
    triggered: true,
    outcome: "launched",
    thread_id: "scheduled-chat",
  });

  await act(() => result.current.mutateAsync("task-1"));
  expect(client.getQueryState(sidebarKey)?.isInvalidated).toBe(true);
});

it.each([
  ["sidebar", { pollWhenEmpty: false }, 1],
  ["tasks page", undefined, 2],
] as const)(
  "%s keeps the initial fetch and discovers a first task on refresh",
  async (_surface, options, emptyCalls) => {
    rs.useFakeTimers();
    const advance = (ms: number) =>
      act(async () => {
        await rs.advanceTimersByTimeAsync(ms);
      });
    try {
      fetchTasks.mockResolvedValue([]);
      const { client, wrapper } = setup();
      const { result } = renderHook(() => useScheduledTasks(options), {
        wrapper,
      });
      await advance(100);
      expect(result.current.data).toEqual([]);
      expect(fetchTasks).toHaveBeenCalledTimes(1);

      await advance(IDLE_POLL_MS);
      expect(fetchTasks).toHaveBeenCalledTimes(emptyCalls);

      fetchTasks.mockResolvedValue([TASK]);
      await act(async () => {
        await client.invalidateQueries({ queryKey: ["scheduled-tasks"] });
      });
      await advance(100);
      expect(result.current.data).toEqual([TASK]);
      expect(fetchTasks).toHaveBeenCalledTimes(emptyCalls + 1);

      await advance(IDLE_POLL_MS);
      expect(fetchTasks).toHaveBeenCalledTimes(emptyCalls + 2);
    } finally {
      rs.useRealTimers();
    }
  },
);
