import type { Message } from "@langchain/langgraph-sdk";
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  rs,
  test,
} from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";

const nav = rs.hoisted(() => ({ activeThreadId: null as string | null }));

rs.mock("next/navigation", () => ({
  useRouter: () => ({ push: rs.fn(), replace: rs.fn(), refresh: rs.fn() }),
  usePathname: () =>
    nav.activeThreadId
      ? `/workspace/chats/${nav.activeThreadId}`
      : "/workspace/chats",
  useSearchParams: () => new URLSearchParams(),
  useParams: () =>
    nav.activeThreadId ? { thread_id: nav.activeThreadId } : {},
}));

import { SidebarProvider } from "@/components/ui/sidebar";
import { RecentChatList } from "@/components/workspace/recent-chat-list";
import {
  SidebarScheduleProvider,
  useMarkOpenSidebarResult,
} from "@/components/workspace/sidebar-schedule-status";
import { ThreadDeleteDialogProvider } from "@/components/workspace/thread-delete-dialog";
import { AuthProvider } from "@/core/auth/AuthProvider";
import type { User } from "@/core/auth/types";
import type { Locale } from "@/core/i18n";
import { I18nProvider } from "@/core/i18n/context";
import type { ScheduledTask } from "@/core/scheduled-tasks/types";
import {
  INFINITE_THREADS_QUERY_KEY_PREFIX,
  useInfiniteThreads,
  type InfiniteThreadsData,
} from "@/core/threads/hooks";
import type { AgentThread } from "@/core/threads/types";

import { expectNoRawIdentifiers } from "../../helpers/readable";
import { makeScheduledTask } from "../../helpers/scheduled-fixtures";

const RUN_THREAD = "83d5133d-f8aa-4095-9bba-2aca03f8f61c";
const FEISHU_THREAD = "4b0f3c55-0c1e-4f0a-9d7e-5f1f8f0b6e21";
const GITHUB_THREAD = "f7f4a0c2-6a43-4c55-b6a8-1bb2b8e2d3a9";
const OWN_THREAD = "c04264b7-891e-451a-92af-8c084e1eed55";

function thread(
  id: string,
  title: string,
  metadata: Record<string, unknown>,
  unread: boolean,
): AgentThread {
  return {
    thread_id: id,
    created_at: "2026-10-05T12:00:00Z",
    updated_at: "2026-10-05T12:22:04Z",
    metadata,
    status: "idle",
    values: {
      title,
      messages: [
        {
          id: "answer-" + id,
          type: "ai",
          content: "Final answer",
          run_id: "run-" + id,
        },
      ],
    },
    execution_run_id: "run-" + id,
    unread,
  } as unknown as AgentThread;
}

const THREADS: AgentThread[] = [
  thread(
    RUN_THREAD,
    "Release checklist reminder · 10-05 20:21",
    { deerflow_origin: { kind: "schedule" }, scheduled_task_id: "task-1" },
    true,
  ),
  thread(
    FEISHU_THREAD,
    "Weekly numbers",
    { channel_source: { type: "im_channel", provider: "feishu" } },
    true,
  ),
  thread(
    GITHUB_THREAD,
    "Review the docs PR",
    {
      deerflow_origin: { kind: "github", provider: "github" },
      channel_source: { type: "im_channel", provider: "github" },
    },
    false,
  ),
  thread(OWN_THREAD, "Every weekday at 9am, check the release", {}, false),
];

const clients: QueryClient[] = [];
const NEW_RUN = "2026-12-08T09:45:00Z";
const OLD_RUN = "2026-12-08T08:45:00Z";

function cacheThreads(queryClient: QueryClient, threads: AgentThread[]) {
  queryClient.setQueryData<InfiniteThreadsData>(
    [...INFINITE_THREADS_QUERY_KEY_PREFIX, { archived: false }],
    {
      pages: [{ threads, hiddenCount: 0, hasMore: false }],
      pageParams: [0],
    },
  );
}

function OpenChatResult({
  threadId,
  ready,
  messages,
}: {
  threadId: string | null;
  ready: boolean;
  messages?: readonly Message[];
}) {
  const { data } = useInfiniteThreads({ archived: false }, { enabled: false });
  const thread = data?.pages.flat().find((item) => item.thread_id === threadId);
  useMarkOpenSidebarResult(
    threadId,
    thread,
    ready,
    messages ?? thread?.values?.messages ?? [],
  );
  return null;
}

function renderList(
  locale: Locale,
  activeThreadId: string | null = null,
  threads: AgentThread[] = THREADS,
  schedules: ScheduledTask[] = [],
  userId = "user-1",
  sidebarRunStatus = true,
) {
  nav.activeThreadId = activeThreadId;
  document.cookie = `locale=${locale}; path=/`;
  // Cached thread pages never go stale, so the list renders them without a
  // backend.
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  clients.push(queryClient);
  queryClient.setQueryData(["scheduled-tasks"], schedules);
  cacheThreads(queryClient, threads);
  const user = {
    id: userId,
    email: "user@example.test",
    system_role: "user",
  } as User;
  const layout = (
    sidebarOpen = true,
    ready = true,
    messages?: readonly Message[],
  ) => (
    <I18nProvider initialLocale={locale}>
      <QueryClientProvider client={queryClient}>
        <AuthProvider initialUser={user}>
          <SidebarProvider>
            <ThreadDeleteDialogProvider>
              <SidebarScheduleProvider enabled={sidebarRunStatus}>
                {sidebarOpen && <RecentChatList />}
                <OpenChatResult
                  threadId={nav.activeThreadId}
                  ready={ready}
                  messages={messages}
                />
              </SidebarScheduleProvider>
            </ThreadDeleteDialogProvider>
          </SidebarProvider>
        </AuthProvider>
      </QueryClientProvider>
    </I18nProvider>
  );
  const view = render(layout());
  return {
    ...view,
    queryClient,
    show(
      threadId: string | null,
      sidebarOpen = true,
      ready = true,
      messages?: readonly Message[],
    ) {
      nav.activeThreadId = threadId;
      view.rerender(layout(sidebarOpen, ready, messages));
    },
  };
}

function rowLink(threadId: string): HTMLElement {
  const link = document.querySelector<HTMLElement>(
    `a[href="/workspace/chats/${threadId}"]`,
  );
  expect(link).not.toBeNull();
  return link!;
}

function ownStatus(label: string) {
  return within(rowLink(OWN_THREAD)).queryByRole("img", { name: label });
}

beforeEach(() => {
  rs.spyOn(Date, "now").mockReturnValue(Date.parse("2026-12-08T09:00:00Z"));
});

afterEach(() => {
  rs.restoreAllMocks();
  cleanup();
  window.localStorage.clear();
  nav.activeThreadId = null;
  document.cookie = "locale=; max-age=0; path=/";
  clients.splice(0).forEach((client) => client.clear());
});

describe("RecentChatList origin markers and unread state", () => {
  test("the disabled feature ignores cached status and schedules but keeps the original clock and unread dot", () => {
    renderList(
      "en-US",
      null,
      [{ ...THREADS[0]!, execution_status: "failed" }],
      [makeScheduledTask()],
      "user-1",
      false,
    );
    const row = within(rowLink(RUN_THREAD));
    expect(row.queryByRole("img", { name: "Run failed" })).toBeNull();
    expect(row.getByRole("img", { name: "Scheduled run" })).not.toBeNull();
    expect(row.getByTestId("thread-unread-dot")).not.toBeNull();
    expect(
      screen.queryByRole("link", { name: "Daily report Scheduled" }),
    ).toBeNull();
  });

  test("an unread scheduled run shows the clock, its title and the dot", async () => {
    renderList("en-US");
    const link = await screen.findByRole("link", {
      name: "Scheduled run, Release checklist reminder · 10-05 20:21, unread",
    });
    expect(link.getAttribute("data-unread")).toBe("true");
    expect(
      within(link).getByRole("img", { name: "Scheduled run" }),
    ).not.toBeNull();
    const dot = within(link).getByTestId("thread-unread-dot");
    expect(dot.textContent).toBe("Unread");
    expect(dot.querySelector('[aria-hidden="true"]')).not.toBeNull();
  });

  test("an IM thread shows its provider icon, chip and dot; a read thread has no dot", async () => {
    renderList("en-US");
    const feishu = await screen.findByRole("link", {
      name: "From Feishu, Weekly numbers, unread",
    });
    expect(
      within(feishu).getByRole("img", { name: "From Feishu" }),
    ).not.toBeNull();
    // The provider chip: localized name, "From …" tooltip.
    expect(
      within(feishu).getByText("Feishu").parentElement?.getAttribute("title"),
    ).toBe("From Feishu");
    expect(within(feishu).queryByTestId("thread-unread-dot")).not.toBeNull();

    const github = rowLink(GITHUB_THREAD);
    expect(
      within(github).getByRole("img", { name: "From GitHub" }),
    ).not.toBeNull();
    expect(within(github).queryByTestId("thread-unread-dot")).toBeNull();
    expect(github.getAttribute("aria-label")).toBeNull();

    const own = rowLink(OWN_THREAD);
    expect(within(own).queryByTestId("thread-origin-icon")).toBeNull();
    expect(within(own).queryByTestId("thread-unread-dot")).toBeNull();
  });

  test("the open thread never shows the dot, even while it is unread", async () => {
    renderList("en-US", RUN_THREAD);
    await screen.findByRole("link", {
      name: "From Feishu, Weekly numbers, unread",
    });
    const active = rowLink(RUN_THREAD);
    expect(active.getAttribute("data-active")).toBe("true");
    expect(within(active).queryByTestId("thread-unread-dot")).toBeNull();
    expect(active.getAttribute("aria-label")).toBeNull();
    expect(active.getAttribute("data-unread")).toBeNull();
    // The marker stays: it says who created the thread, not whether it is read.
    expect(
      within(active).getByRole("img", { name: "Scheduled run" }),
    ).not.toBeNull();
  });

  test("zh-CN labels read naturally", async () => {
    renderList("zh-CN");
    const run = await screen.findByRole("link", {
      name: "定时运行，Release checklist reminder · 10-05 20:21，未读",
    });
    expect(within(run).getByRole("img", { name: "定时运行" })).not.toBeNull();
    expect(within(run).getByTestId("thread-unread-dot").textContent).toBe(
      "未读",
    );
    const feishu = screen.getByRole("link", {
      name: "来自飞书，Weekly numbers，未读",
    });
    expect(
      within(feishu).getByRole("img", { name: "来自飞书" }),
    ).not.toBeNull();
    expect(
      within(feishu).getByText("飞书").parentElement?.getAttribute("title"),
    ).toBe("来自飞书");
    expect(
      within(rowLink(GITHUB_THREAD)).getByRole("img", { name: "来自 GitHub" }),
    ).not.toBeNull();
  });

  test("the list shows no raw identifiers", async () => {
    const { container } = renderList("en-US");
    await screen.findByRole("link", {
      name: "From Feishu, Weekly numbers, unread",
    });
    expectNoRawIdentifiers(container);
    expect(container.textContent).not.toContain("feishu");
    expect(container.textContent).not.toContain("channel");
  });
});

describe("RecentChatList execution status", () => {
  const statuses = [
    ["queued", "Queued", "排队中"],
    ["running", "Running", "运行中"],
    ["waiting", "Waiting for your reply", "等你回复"],
    ["failed", "Run failed", "执行失败"],
    ["completed", "Completed", "已完成"],
  ] as const;

  test.each([
    ["completed", "Completed"],
    ["failed", "Run failed"],
  ] as const)(
    "opening a %s chat dismisses just that result for this browser account",
    (state, label) => {
      const result = {
        ...thread(OWN_THREAD, "Daily summary", {}, true),
        execution_status: state,
        execution_created_at: "2026-12-08T09:45:00Z",
      };
      const renderRun = (changes: Partial<AgentThread> = {}, userId?: string) =>
        renderList("en-US", null, [{ ...result, ...changes }], [], userId);

      const initial = renderRun();
      expect(ownStatus(label)).not.toBeNull();
      initial.show(OWN_THREAD);
      initial.show(null);
      expect(ownStatus(label)).toBeNull();
      expect(
        within(rowLink(OWN_THREAD)).getByTestId("thread-unread-dot"),
      ).not.toBeNull();
      initial.unmount();

      const reopened = renderRun({ updated_at: "2026-12-08T10:30:00Z" });
      expect(ownStatus(label)).toBeNull();
      expect(
        within(rowLink(OWN_THREAD)).getByTestId("thread-unread-dot"),
      ).not.toBeNull();
      reopened.unmount();

      const otherAccount = renderRun({}, "user-2");
      expect(ownStatus(label)).not.toBeNull();
      otherAccount.unmount();

      renderRun({ execution_created_at: "2026-12-08T11:00:00Z" });
      expect(ownStatus(label)).not.toBeNull();
    },
  );

  test.each([
    ["completed", "Completed"],
    ["failed", "Run failed"],
  ] as const)(
    "acknowledges an active %s result, not the result on another chat",
    async (state, label) => {
      const running = {
        ...thread(OWN_THREAD, "Daily summary", {}, true),
        execution_status: "running" as const,
        execution_created_at: "2026-12-08T09:45:00Z",
      };
      const other = {
        ...THREADS[0]!,
        execution_status: state,
        execution_created_at: NEW_RUN,
      };
      const result = { ...running, execution_status: state };
      const open = renderList("en-US", OWN_THREAD, [running, other]);
      expect(ownStatus("Running")).not.toBeNull();

      act(() => cacheThreads(open.queryClient, [result, other]));
      await waitFor(() => expect(ownStatus("Running")).toBeNull());
      expect(ownStatus(label)).toBeNull();
      expect(
        within(rowLink(RUN_THREAD)).getByRole("img", { name: label }),
      ).not.toBeNull();
      open.unmount();

      const away = renderList("en-US", null, [result, other]);
      expect(ownStatus(label)).toBeNull();
      away.unmount();

      renderList("en-US", null, [
        { ...result, execution_created_at: "2026-12-08T11:00:00Z" },
      ]);
      expect(ownStatus(label)).not.toBeNull();
    },
  );

  test("marks only the displayed result while the sidebar list is unmounted", async () => {
    const completed = {
      ...thread(OWN_THREAD, "Daily summary", {}, false),
      execution_status: "completed" as const,
      execution_created_at: NEW_RUN,
    };
    const other = { ...completed, thread_id: RUN_THREAD };
    const view = renderList("en-US", null, [completed, other]);

    view.show(OWN_THREAD, false, false);
    expect(screen.queryAllByRole("link")).toHaveLength(0);
    view.show(null);
    expect(ownStatus("Completed")).not.toBeNull();

    // A loaded metadata snapshot is not evidence that history displayed it.
    view.show(OWN_THREAD, false, true, []);
    view.show(null);
    expect(ownStatus("Completed")).not.toBeNull();

    view.show(OWN_THREAD, false);
    view.show(null);
    expect(ownStatus("Completed")).toBeNull();
    expect(
      within(rowLink(RUN_THREAD)).getByRole("img", { name: "Completed" }),
    ).not.toBeNull();

    act(() =>
      cacheThreads(view.queryClient, [
        { ...completed, execution_created_at: "2026-12-08T11:00:00Z" },
        other,
      ]),
    );
    await waitFor(() => expect(ownStatus("Completed")).not.toBeNull());
  });

  test("a fresh browser skips historical results but shows the next interactive result even if it is not unread", async () => {
    const result = {
      ...thread(OWN_THREAD, "Daily report", {}, false),
      execution_status: "completed" as const,
      execution_created_at: OLD_RUN,
    };
    const view = renderList("en-US", null, [result]);
    expect(ownStatus("Completed")).toBeNull();

    const next = { ...result, execution_created_at: NEW_RUN };
    act(() => cacheThreads(view.queryClient, [next]));
    await waitFor(() => expect(ownStatus("Completed")).not.toBeNull());
    view.unmount();

    rs.mocked(Date.now).mockReturnValue(Date.parse("2026-12-08T10:00:00Z"));
    renderList("en-US", null, [next]);
    expect(ownStatus("Completed")).not.toBeNull();
  });

  test.each([false, true])(
    "keeps the result of an in-flight run observed on first use (scheduled: %s)",
    async (scheduled) => {
      const chat = thread(OWN_THREAD, "Daily report", {}, false);
      const inFlight = {
        ...chat,
        execution_status: "running" as const,
        execution_created_at: OLD_RUN,
      };
      const task = makeScheduledTask({
        origin_thread_id: OWN_THREAD,
        active_run_status: "running",
        latest_occurrence_status: "running",
        latest_occurrence_created_at: OLD_RUN,
        last_run_id: "earlier",
      });
      const view = scheduled
        ? renderList("en-US", null, [chat], [task])
        : renderList("en-US", null, [inFlight]);
      expect(ownStatus("Running")).not.toBeNull();
      act(() => {
        if (scheduled) {
          view.queryClient.setQueryData(
            ["scheduled-tasks"],
            [
              {
                ...task,
                active_run_status: null,
                latest_occurrence_status: "success",
                last_run_id: "finished",
              },
            ],
          );
        } else {
          cacheThreads(view.queryClient, [
            { ...inFlight, execution_status: "completed" },
          ]);
        }
      });
      await waitFor(() => expect(ownStatus("Completed")).not.toBeNull());
    },
  );

  test("future or unrecognized statuses leave the chat link usable", () => {
    const unknown = ["future_status", "constructor"].map(
      (execution_status) => ({
        ...thread(execution_status, "Old client", {}, false),
        execution_status,
      }),
    ) as unknown as AgentThread[];
    renderList("en-US", null, unknown);
    for (const row of unknown) {
      const link = rowLink(row.thread_id);
      expect(link.textContent).toBe("Old client");
      expect(within(link).queryByRole("img")).toBeNull();
    }
  });

  test("stopping a chat leaves its title and unread dot, without a stop badge", () => {
    const stopped = {
      ...thread("stopped", "Research", {}, true),
      execution_status: "stopped" as const,
    };
    renderList("en-US", null, [stopped]);
    const link = screen.getByRole("link", { name: "Research, unread" });
    expect(within(link).queryByRole("img")).toBeNull();
    expect(within(link).getByTestId("thread-unread-dot")).not.toBeNull();
  });

  for (const [locale, scheduled] of [
    ["en-US", false],
    ["zh-CN", false],
    ["en-US", true],
  ] as const) {
    const name = scheduled
      ? "a scheduled chat keeps the origin clock next to its latest run marker"
      : `shows the latest run without hiding unread or older chats (${locale})`;
    test(name, () => {
      const metadata = scheduled
        ? { deerflow_origin: { kind: "schedule" } }
        : {};
      const rows = statuses.map(([execution_status], index) => ({
        ...thread(`status-${index}`, `Report ${index}`, metadata, true),
        execution_status,
        execution_created_at: NEW_RUN,
      }));
      const view = renderList(
        locale,
        null,
        scheduled ? rows : [...rows, ...THREADS],
      );
      for (const [index, [status, en, zh]] of statuses.entries()) {
        const label = locale === "en-US" ? en : zh;
        const link = screen.getByRole("link", { name: new RegExp(label) });
        expect(link.getAttribute("href")).toBe(
          `/workspace/chats/status-${index}`,
        );
        const contents = within(link);
        const marker = contents.getByRole("img", { name: label });
        if (scheduled) {
          expect(contents.getAllByRole("img")).toHaveLength(2);
          expect(
            contents.getByRole("img", { name: "Scheduled run" }),
          ).not.toBeNull();
          expect(link.textContent).not.toMatch(/\d+:\d+/);
        }
        expect(marker.title).toBe(label);
        expect(marker.tabIndex).toBe(-1);
        if (status === "completed" || status === "failed") {
          const dot = marker.querySelector('[aria-hidden="true"]')!;
          expect(dot.classList.contains("size-2")).toBe(true);
          expect(dot.classList.contains("rounded-full")).toBe(true);
          expect(
            dot.classList.contains(
              status === "completed" ? "bg-run-completed" : "bg-destructive",
            ),
          ).toBe(true);
        } else {
          const svg = marker.querySelector("svg")!;
          expect(svg.getAttribute("aria-hidden")).toBe("true");
          expect(svg.classList.contains("motion-safe:animate-spin")).toBe(
            status === "running" || status === "queued",
          );
          if (status === "running") {
            expect(svg.querySelector("circle")).not.toBeNull();
            expect(svg.querySelector("path")).not.toBeNull();
          }
        }
        expect(contents.queryByTestId("thread-unread-dot")).toBeNull();
        expect(link.getAttribute("aria-label")).toContain(
          locale === "en-US" ? "unread" : "未读",
        );
        expect(
          within(link.closest("li")!).getByRole("button", {
            name: locale === "en-US" ? "More" : "更多",
          }),
        ).not.toBeNull();
      }
      // An old idle thread with no run evidence isn't a successful run.
      if (scheduled) {
        view.show("status-4");
        const completed = rowLink("status-4");
        expect(
          within(completed).queryByRole("img", { name: "Completed" }),
        ).toBeNull();
        expect(
          within(completed).getByRole("img", { name: "Scheduled run" }),
        ).not.toBeNull();
      } else {
        expect(within(rowLink(OWN_THREAD)).queryByRole("img")).toBeNull();
      }
    });
  }
});

describe("configured schedule rows", () => {
  const scheduled = makeScheduledTask();

  test.each([
    scheduled,
    {
      ...scheduled,
      latest_occurrence_status: "failed" as const,
      last_thread_id: RUN_THREAD,
    },
  ])("does not add a page-created schedule to Recent Chats (%j)", (task) => {
    renderList("en-US", null, [], [task]);
    expect(screen.queryAllByRole("link")).toHaveLength(0);
  });
  test.each([
    ["en-US", "Goal not met", false],
    ["zh-CN", "目标未达成", false],
    ["en-US", "Couldn't check the goal", true],
  ] as const)(
    "shows the goal outcome without treating it as a run failure (%s, %s)",
    (locale, label, goalCheckFailed) => {
      const chat = thread(OWN_THREAD, "Daily report", {}, false);
      const once = {
        ...scheduled,
        origin_thread_id: OWN_THREAD,
        schedule_type: "once",
        status: "failed",
        latest_occurrence_status: "unmet",
        latest_occurrence_created_at: NEW_RUN,
        latest_occurrence_goal_check_failed: goalCheckFailed,
      } as const;
      renderList(locale, null, [chat], [once]);
      const marker = ownStatus(label);
      expect(marker?.querySelector(".bg-run-attention")).toBeTruthy();
      expect(marker?.querySelector(".bg-destructive")).toBeNull();
    },
  );

  test.each([
    ["paused after 3 unmet scheduled goal runs", "Goal not met", false],
    ["goal_not_met_yet", null, false],
    ["goal_not_met_yet", null, true],
  ] as const)(
    "renders pause %s with run marker %s (unread: %s)",
    (lastError, label, unread) => {
      const chat = {
        ...thread(
          OWN_THREAD,
          "Daily report",
          { deerflow_origin: { kind: "schedule" } },
          unread,
        ),
        execution_status: "completed" as const,
        execution_created_at: NEW_RUN,
      };
      renderList(
        "en-US",
        null,
        [chat],
        [
          {
            ...scheduled,
            origin_thread_id: OWN_THREAD,
            status: "paused",
            last_error: lastError,
            updated_at: "2026-12-08T10:30:00Z",
            latest_occurrence_status: "unmet",
            latest_occurrence_created_at: "2026-12-08T10:00:00Z",
          },
        ],
      );
      const row = within(rowLink(OWN_THREAD));
      expect(ownStatus("Scheduled run")).not.toBeNull();
      expect(row.getAllByRole("img")).toHaveLength(label ? 2 : 1);
      if (label) {
        expect(
          ownStatus(label)?.querySelector(".bg-run-attention"),
        ).toBeTruthy();
      }
      expect(Boolean(row.queryByTestId("thread-unread-dot"))).toBe(unread);
      expect(ownStatus("Completed")).toBeNull();
    },
  );

  test("does not acknowledge a newly polled occurrence before its result is shown", () => {
    const chat = {
      ...thread(OWN_THREAD, "Daily report", {}, false),
      execution_status: "completed" as const,
      execution_created_at: NEW_RUN,
    };
    const viewed = {
      ...scheduled,
      thread_id: OWN_THREAD,
      context_mode: "reuse_thread" as const,
      latest_occurrence_status: "success" as const,
      latest_occurrence_created_at: NEW_RUN,
      last_run_at: NEW_RUN,
      last_run_id: chat.execution_run_id ?? null,
      last_thread_id: OWN_THREAD,
    };
    const view = renderList("en-US", OWN_THREAD, [chat], [viewed]);
    view.show(OWN_THREAD, false);
    const nextTime = "2026-12-08T11:00:00Z";
    act(() => {
      view.queryClient.setQueryData(
        ["scheduled-tasks"],
        [
          {
            ...viewed,
            latest_occurrence_created_at: nextTime,
            last_run_at: nextTime,
            last_run_id: "next",
          },
        ],
      );
    });
    view.show(OWN_THREAD, false);
    view.show(null);
    expect(ownStatus("Completed")).not.toBeNull();
  });

  test("restores the waiting clock in a reused chat only after viewing its result", async () => {
    const chat = {
      ...thread(
        OWN_THREAD,
        "Daily report",
        { deerflow_origin: { kind: "schedule" } },
        true,
      ),
      execution_status: "completed" as const,
      execution_created_at: NEW_RUN,
    };
    const task = makeScheduledTask({
      thread_id: OWN_THREAD,
      context_mode: "reuse_thread",
      latest_occurrence_status: "success",
      latest_occurrence_created_at: NEW_RUN,
      last_run_at: NEW_RUN,
      last_run_id: chat.execution_run_id ?? null,
      last_thread_id: OWN_THREAD,
    });
    const view = renderList("en-US", null, [chat], [task]);
    expect(ownStatus("Completed")).not.toBeNull();
    expect(ownStatus("Scheduled")).toBeNull();

    view.show(OWN_THREAD, true, false);
    expect(ownStatus("Completed")).not.toBeNull();
    view.show(OWN_THREAD);
    expect(ownStatus("Completed")).toBeNull();
    expect(ownStatus("Scheduled run")).not.toBeNull();
    expect(ownStatus("Scheduled")).not.toBeNull();

    view.show(null);
    expect(ownStatus("Scheduled")).toBeNull();
    expect(
      within(rowLink(OWN_THREAD)).getByTestId("thread-unread-dot"),
    ).not.toBeNull();

    act(() => cacheThreads(view.queryClient, [{ ...chat, unread: false }]));
    await waitFor(() => expect(ownStatus("Scheduled")).not.toBeNull());
  });

  test("acknowledging a linked schedule survives task edits, not a new occurrence", () => {
    const chat = {
      ...thread(OWN_THREAD, "Daily report", {}, false),
      execution_status: "completed" as const,
      execution_created_at: NEW_RUN,
    };
    const task = {
      ...scheduled,
      origin_thread_id: OWN_THREAD,
      latest_occurrence_status: "success" as const,
      latest_occurrence_created_at: NEW_RUN,
      last_run_id: chat.execution_run_id ?? null,
      last_run_at: NEW_RUN,
      last_thread_id: OWN_THREAD,
    };
    const first = renderList("en-US", null, [chat], [task]);
    expect(ownStatus("Completed")).not.toBeNull();
    first.show(OWN_THREAD);
    expect(ownStatus("Completed")).toBeNull();
    first.unmount();

    const edited = { ...task, updated_at: "2026-12-08T11:30:00Z" };
    const second = renderList("en-US", null, [chat], [edited]);
    expect(ownStatus("Completed")).toBeNull();
    second.unmount();

    renderList(
      "en-US",
      null,
      [chat],
      [
        {
          ...edited,
          last_run_id: "second",
          latest_occurrence_created_at: "2026-12-08T11:00:00Z",
        },
      ],
    );
    expect(ownStatus("Completed")).not.toBeNull();
  });

  test.each([false, true])(
    "a linked schedule uses one clock on its chat row (scheduled origin: %s)",
    (hasOrigin) => {
      const own = {
        ...thread(
          OWN_THREAD,
          "Daily report",
          hasOrigin ? { deerflow_origin: { kind: "schedule" } } : {},
          false,
        ),
        execution_status: "completed" as const,
        execution_created_at: "2026-12-01T09:59:50Z",
      };
      const view = renderList(
        "en-US",
        null,
        [own],
        [{ ...scheduled, origin_thread_id: OWN_THREAD }],
      );
      const clock = hasOrigin ? "Scheduled run" : "Scheduled";
      expect(ownStatus(clock)).not.toBeNull();
      expect(within(rowLink(OWN_THREAD)).getAllByRole("img")).toHaveLength(1);
      view.show(OWN_THREAD);
      expect(ownStatus(clock)).not.toBeNull();
      expect(ownStatus("Completed")).toBeNull();
      expect(screen.getAllByRole("link")).toHaveLength(1);
    },
  );
});
