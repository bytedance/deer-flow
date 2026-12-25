import { afterEach, describe, expect, rs, test } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";

import { TaskDetail } from "@/components/workspace/scheduled-tasks/task-detail";
import type { ChannelConnection } from "@/core/channels/types";
import { I18nProvider } from "@/core/i18n/context";
import type {
  ScheduledTask,
  ScheduledTaskRun,
} from "@/core/scheduled-tasks/types";

import { expectNoRawIdentifiers } from "../../../helpers/readable";
import { loadLiveMinuteTask } from "../../../helpers/scheduled-fixtures";

const { fetchRuns, listConnections, resume } = rs.hoisted(() => ({
  resume: rs.fn(),
  fetchRuns: rs.fn(),
  listConnections: rs.fn(async (): Promise<ChannelConnection[]> => []),
}));

rs.mock("@/core/channels/api", () => ({
  listChannelConnections: listConnections,
}));

rs.mock("@/core/scheduled-tasks/api", () => ({
  fetchScheduledTaskRuns: fetchRuns,
  pauseScheduledTask: rs.fn(),
  resumeScheduledTask: resume,
  triggerScheduledTask: rs.fn(),
  deleteScheduledTask: rs.fn(),
}));
rs.mock("@/core/models/hooks", () => ({
  useModels: () => ({ models: [], tokenUsageEnabled: true }),
}));
rs.mock("next/navigation", () => ({
  useRouter: () => ({ push: rs.fn(), replace: rs.fn() }),
}));
rs.mock("next/link", () => ({
  default: ({
    href,
    children,
    ...rest
  }: {
    href: string;
    children: ReactNode;
  } & Record<string, unknown>) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

const clients: QueryClient[] = [];
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  fetchRuns.mockReset();
  resume.mockReset();
  listConnections.mockReset();
  listConnections.mockResolvedValue([]);
  document.cookie = "locale=; max-age=0; path=/";
});

function task(overrides: Partial<ScheduledTask> = {}): ScheduledTask {
  return {
    id: "task-0123456789abcdef0123",
    thread_id: null,
    context_mode: "fresh_thread_per_run",
    assistant_id: "lead_agent",
    title: "Release checklist",
    prompt: "Read release-checklist.md and list every unchecked item.",
    schedule_type: "cron",
    schedule_spec: { cron: "0 9 * * 1-5" },
    timezone: "Asia/Shanghai",
    status: "enabled",
    next_run_at: "2099-10-07T01:00:00+00:00",
    last_run_at: null,
    last_run_id: null,
    last_thread_id: null,
    last_error: null,
    run_count: 0,
    goal_objective: null,
    max_runs: null,
    end_at: null,
    origin_thread_id: null,
    standing_notes: [],
    stop_condition: null,
    automatic_runs_used: 0,
    active_run_status: null,
    created_at: "2026-10-05T00:00:00+00:00",
    updated_at: "2026-10-05T00:00:00+00:00",
    ...overrides,
  };
}

function run(overrides: Partial<ScheduledTaskRun> = {}): ScheduledTaskRun {
  return {
    id: "task-run-0123456789abcdef01",
    task_id: "task-0123456789abcdef0123",
    thread_id: "83d5133d-f8aa-4095-9bba-2aca03f8f61c",
    run_id: "41e5fae0-0ffd-4af7-809b-c71d6dd2bb39",
    scheduled_for: "2026-10-05T12:21:53+00:00",
    trigger: "scheduled",
    status: "success",
    error: null,
    attempt_count: 1,
    started_at: null,
    finished_at: "2026-10-05T12:22:04+00:00",
    created_at: "2026-10-05T12:21:53+00:00",
    run_number: 2,
    total_tokens: 43651,
    summary: "Every item is already checked.",
    ...overrides,
  };
}

function renderDetail(
  value: ScheduledTask,
  {
    runs = [],
    locale = "en-US",
    toolEnabled = true,
    createBlocked = false,
  }: {
    /** One history, or the page at each offset. */
    runs?: ScheduledTaskRun[] | ((offset: number) => ScheduledTaskRun[]);
    locale?: "en-US" | "zh-CN";
    toolEnabled?: boolean;
    createBlocked?: boolean;
  } = {},
) {
  document.cookie = `locale=${locale}; path=/`;
  if (typeof runs === "function") {
    fetchRuns.mockImplementation(
      async (_taskId: string, { offset }: { offset: number }) => runs(offset),
    );
  } else {
    fetchRuns.mockResolvedValue(runs);
  }
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  clients.push(client);
  return render(
    <QueryClientProvider client={client}>
      <I18nProvider initialLocale={locale}>
        <TaskDetail
          task={value}
          toolEnabled={toolEnabled}
          createBlocked={createBlocked}
          onEdit={rs.fn()}
          onDuplicate={rs.fn()}
        />
      </I18nProvider>
    </QueryClientProvider>,
  );
}

describe("TaskDetail", () => {
  test("shows the additional group's name, never its binding or chat identifier", async () => {
    listConnections.mockResolvedValue([
      {
        id: "connection-secret-id",
        provider: "feishu",
        status: "connected",
        workspace_id: "oc_secret_chat",
        workspace_name: "Planning team",
        scopes: [],
        metadata: { chat_id: "oc_secret_chat", chat_type: "group" },
      },
    ]);
    renderDetail(
      task({ notification_group_connection_id: "connection-secret-id" }),
    );
    await screen.findByText("Planning team");
    const section = screen.getByTestId("scheduled-task-notification-group");
    expect(section.textContent).toContain(
      "Your personal notifications stay unchanged",
    );
    expect(section.textContent).not.toContain("connection-secret-id");
    expect(section.textContent).not.toContain("oc_secret_chat");
  });

  test("retains an unavailable group indication when its connection is missing", async () => {
    renderDetail(
      task({ notification_group_connection_id: "missing-connection-id" }),
    );
    await screen.findByText("Selected group unavailable");
    expect(
      screen.getByTestId("scheduled-task-notification-group").textContent,
    ).not.toContain("missing-connection-id");
  });

  test("an active task shows Runs, Stops when, goal, Does, notes and history without raw identifiers", async () => {
    const view = renderDetail(
      task({
        stop_condition: "every item on the checklist is checked",
        goal_objective: "status.md lists every unchecked item",
        max_runs: 60,
        automatic_runs_used: 2,
        standing_notes: ["Skip the docs section"],
        origin_thread_id: "c04264b7-891e-451a-92af-8c084e1eed55",
        run_count: 2,
        last_run_at: "2026-10-05T12:21:53+00:00",
      }),
      { runs: [run()] },
    );
    await screen.findByTestId("scheduled-run-row");
    const detail = screen.getByTestId("scheduled-task-detail");
    for (const label of [
      "Runs",
      "Stops when",
      "Each run's goal",
      "Does",
      "Notes from chat",
      "History",
    ]) {
      expect(within(detail).getByText(label)).toBeTruthy();
    }
    expect(detail.textContent).toContain("Weekdays at 09:00 (Asia/Shanghai)");
    expect(screen.getByTestId("scheduled-task-stops-when").textContent).toBe(
      "every item on the checklist is checked, pauses itself",
    );
    for (const line of [
      "Safety cap: 2 of 60 runs used",
      "Trial runs don't count.",
      "Pauses after 3 runs in a row miss the goal",
    ]) {
      expect(within(detail).getByText(line)).toBeTruthy();
    }
    expect(screen.getByTestId("scheduled-task-status").textContent).toBe(
      "Active",
    );
    expect(screen.getByTestId("scheduled-task-notes").textContent).toBe(
      "Skip the docs section",
    );
    const row = screen.getByTestId("scheduled-run-row");
    expect(row.getAttribute("data-run-id")).toBe(
      "41e5fae0-0ffd-4af7-809b-c71d6dd2bb39",
    );
    expect(row.textContent).toContain("Run 2");
    expect(row.textContent).toContain("43.7K tokens");
    expect(
      within(row)
        .getByRole("link", { name: /Open chat/ })
        .getAttribute("href"),
    ).toBe("/workspace/chats/83d5133d-f8aa-4095-9bba-2aca03f8f61c");
    expect(
      screen.getByTestId("scheduled-task-origin-link").getAttribute("href"),
    ).toBe("/workspace/chats/c04264b7-891e-451a-92af-8c084e1eed55");
    expect(within(detail).getByRole("button", { name: /Pause/ })).toBeTruthy();
    expect(within(detail).queryByRole("button", { name: /Resume/ })).toBeNull();
    expectNoRawIdentifiers(view.container);
  });

  test("a task paused by its agent explains it and links to that run", async () => {
    renderDetail(
      task({
        status: "paused",
        stop_condition: "every item is checked",
        last_error:
          "stopped by the agent in run 41e5fae0-0ffd-4af7-809b-c71d6dd2bb39",
      }),
      {
        runs: [
          run({
            stop_requested_run_id: "41e5fae0-0ffd-4af7-809b-c71d6dd2bb39",
          }),
        ],
      },
    );
    const notice = await screen.findByTestId("scheduled-task-outcome");
    expect(notice.getAttribute("data-outcome")).toBe("pausedByAgent");
    await screen.findByRole("link", { name: "See that run" });
    expect(
      screen.getByRole("link", { name: "See that run" }).getAttribute("href"),
    ).toBe("/workspace/chats/83d5133d-f8aa-4095-9bba-2aca03f8f61c");
    expect(screen.getByTestId("scheduled-task-status").textContent).toBe(
      "Paused by agent",
    );
    expect(screen.getByTestId("scheduled-task-stops-when").textContent).toMatch(
      /^every item is checked, pauses itself✓ Reached /,
    );
    expect(screen.getByTestId("scheduled-task-next").textContent).toContain(
      "Not running while paused",
    );
  });

  test("Chinese copy keeps a space between an interpolated time and the words after it (live take)", async () => {
    // Recorded live: run 2 (16:48 Asia/Shanghai) found the list done and the
    // agent paused the task; run 1 led in with "…未完成：" and a list.
    // An interval task reads in the viewer's zone, so pin it to the take's.
    const browserOptions = Intl.DateTimeFormat().resolvedOptions();
    const viewerZone = rs
      .spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions")
      .mockReturnValue({ ...browserOptions, timeZone: "Asia/Shanghai" });
    try {
      const { task: live, runs } = loadLiveMinuteTask();
      renderDetail(live, { locale: "zh-CN", runs });
      const notice = await screen.findByTestId("scheduled-task-outcome");
      await waitFor(() =>
        expect(notice.textContent).toContain("16:48 的运行中"),
      );
      expect(notice.textContent).toMatch(
        /在(今天|昨天|\d+月\d+日) 16:48 的运行中，智能体判断停止条件已满足/,
      );
      const stops = screen.getByTestId("scheduled-task-stops-when").textContent;
      expect(stops).toMatch(/✓ 已于(今天|昨天|\d+月\d+日) 16:48 满足$/);
      for (const text of [notice.textContent, stops]) {
        // No time runs straight into the Chinese after it ("16:48满足").
        expect(text).not.toMatch(/\d{2}:\d{2}[一-龥]/);
      }
      const detail = screen.getByTestId("scheduled-task-detail");
      expect(detail.textContent).toContain("每分钟");
      expect(detail.textContent).toContain(
        "清单中还有 2 项未完成：Publish the Docker image — 负责人：Sam Okafor；Post the release notes — 负责人：Nora Lind",
      );
    } finally {
      viewerZone.mockRestore();
    }
  });

  test("a recurring task mid-run reads Running now and blocks changes", async () => {
    renderDetail(task({ status: "enabled", active_run_status: "running" }));
    await screen.findByText("No runs yet");
    expect(screen.getByTestId("scheduled-task-status").textContent).toBe(
      "Running now",
    );
    expect(screen.getByTestId("scheduled-task-next").textContent).toBe(
      "Running now",
    );
    for (const name of ["Pause", "Run once now", "Edit"]) {
      expect(screen.getByRole("button", { name })).toHaveProperty(
        "disabled",
        true,
      );
    }
  });

  test("a paused task never predicts a run from the viewer's wall clock", async () => {
    renderDetail(
      task({
        status: "paused",
        timezone: "Not/AZone",
        next_run_at: "2099-10-07T09:00:00",
        end_at: "2099-10-08T10:00:31",
      }),
    );
    await screen.findByText("No runs yet");
    expect(screen.getByTestId("scheduled-task-next").textContent).toBe(
      "Not running while paused",
    );
    expect(
      screen.getByTestId("scheduled-task-stops-when").textContent,
    ).toContain("2099-10-08 10:00:31");
  });

  test("an unavailable zone still allows a run limit increase without dropping the end time", async () => {
    const source = task({
      status: "completed",
      next_run_at: null,
      timezone: "Not/AZone",
      max_runs: 5,
      automatic_runs_used: 5,
      end_at: "2099-12-31T10:00:31Z",
    });
    resume.mockResolvedValue(source);
    renderDetail(source);
    fireEvent.click(
      await screen.findByRole("button", { name: "Extend limit" }),
    );
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByLabelText(/end by/)).toHaveProperty("disabled", true);
    expect(dialog.getByText(/this browser/i)).toBeTruthy();
    fireEvent.change(dialog.getByRole("spinbutton"), {
      target: { value: "6" },
    });
    fireEvent.click(dialog.getByRole("button", { name: "Resume" }));
    await waitFor(() =>
      expect(resume).toHaveBeenCalledWith(source.id, { max_runs: 6 }),
    );
  });

  test("an unavailable zone cannot remove a frequent chat task's only cap", async () => {
    renderDetail(
      task({
        status: "completed",
        next_run_at: null,
        timezone: "Not/AZone",
        schedule_spec: { cron: "*/5 * * * *" },
        origin_thread_id: "chat",
        end_at: "2020-01-01T10:00:31Z",
      }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Extend limit" }),
    );
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByLabelText(/end by/)).toHaveProperty(
      "value",
      "2020-01-01 10:00:31 UTC",
    );
    expect(dialog.getByRole("checkbox")).toHaveProperty("disabled", true);
    expect(dialog.getByRole("button", { name: "Resume" })).toHaveProperty(
      "disabled",
      true,
    );
  });

  test("a task finished by its run limit offers Extend limit and no Pause", async () => {
    renderDetail(
      task({
        status: "completed",
        next_run_at: null,
        max_runs: 5,
        automatic_runs_used: 5,
      }),
    );
    const notice = await screen.findByTestId("scheduled-task-outcome");
    expect(notice.textContent).toContain("Finished: all 5 runs used");
    expect(
      within(notice).getByRole("button", { name: "Extend limit" }),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Pause" })).toBeNull();
    expect(screen.getByTestId("scheduled-task-next").textContent).toBe(
      "Finished — no more runs",
    );
  });

  test("without the chat tool the stop condition is hidden; caps still show", async () => {
    renderDetail(
      task({
        stop_condition: "the list is empty",
        end_at: "2099-12-31T10:00:00Z",
      }),
      { toolEnabled: false },
    );
    await screen.findByText("No runs yet");
    const stops = screen.getByTestId("scheduled-task-stops-when").textContent;
    expect(stops).not.toContain("the list is empty");
    expect(stops).toMatch(/^At /);
  });

  test("Chinese detail uses the glossary and shows no raw identifiers", async () => {
    const view = renderDetail(
      task({
        title: "发布清单未完成项监控",
        prompt: "读取清单并列出未勾选的项。",
        stop_condition: "清单上的所有项都已勾选",
        max_runs: 5,
        automatic_runs_used: 2,
        context_mode: "reuse_thread",
        thread_id: "f71edb2f-7fbe-45e3-84cf-a3f47c5c0635",
        schedule_type: "interval",
        schedule_spec: { every_seconds: 60 },
        timezone: "UTC",
      }),
      {
        locale: "zh-CN",
        runs: [
          run({ trigger: "manual", run_number: null, summary: null }),
          run({
            id: "task-run-failedfailedfailed01",
            status: "failed",
            error: "boom",
            summary: null,
          }),
        ],
      },
    );
    await screen.findAllByTestId("scheduled-run-row");
    const detail = screen.getByTestId("scheduled-task-detail");
    for (const label of ["运行时间", "何时停止", "执行内容", "运行记录"]) {
      expect(within(detail).getByText(label)).toBeTruthy();
    }
    expect(detail.textContent).toContain("每分钟");
    expect(detail.textContent).not.toContain("每 1 分钟");
    expect(detail.textContent).toContain(
      "清单上的所有项都已勾选，满足后自动暂停",
    );
    expect(detail.textContent).toContain("保险上限：已用 2/5 次");
    expect(detail.textContent).toContain("在已有对话中运行");
    expect(detail.textContent).toContain("试运行");
    expect(detail.textContent).toContain("运行中出错");
    // The raw error sits only inside the closed "Details" disclosure.
    const details = within(detail).getByText("详细信息").closest("details");
    expect(details?.open).toBe(false);
    const visible = Array.from(detail.querySelectorAll("details")).reduce(
      (text, node) => text.replace(node.textContent ?? "", ""),
      view.container.textContent ?? "",
    );
    expect(visible).not.toContain("boom");
    expectNoRawIdentifiers(visible);
  });

  test("a prompt that wraps past two lines gets Show all, measured not guessed", async () => {
    // jsdom has no layout: give the clamped prompt the heights a 375 px
    // column produces for a 120-character prompt (three lines, two shown).
    const prompt =
      "Read release-checklist.md and list every unchecked item, with its owner and due date, for the team.";
    expect(prompt.length).toBeLessThan(180);
    const heights = (element: HTMLElement) =>
      element.dataset.testid === "scheduled-task-prompt"
        ? {
            client: 40,
            scroll: element.className.includes("line-clamp-2") ? 60 : 40,
          }
        : { client: 0, scroll: 0 };
    const client = rs
      .spyOn(HTMLElement.prototype, "clientHeight", "get")
      .mockImplementation(function (this: HTMLElement) {
        return heights(this).client;
      });
    const scroll = rs
      .spyOn(HTMLElement.prototype, "scrollHeight", "get")
      .mockImplementation(function (this: HTMLElement) {
        return heights(this).scroll;
      });
    try {
      renderDetail(task({ prompt }));
      await screen.findByText("No runs yet");
      const showAll = screen.getByRole("button", { name: "Show all" });
      expect(showAll.getAttribute("aria-expanded")).toBe("false");
      fireEvent.click(showAll);
      expect(screen.getByRole("button", { name: "Show less" })).toBeTruthy();
      expect(
        screen.getByTestId("scheduled-task-prompt").className,
      ).not.toContain("line-clamp-2");
    } finally {
      client.mockRestore();
      scroll.mockRestore();
    }
  });

  test("a short prompt that fits gets no Show all", async () => {
    const client = rs
      .spyOn(HTMLElement.prototype, "clientHeight", "get")
      .mockReturnValue(40);
    const scroll = rs
      .spyOn(HTMLElement.prototype, "scrollHeight", "get")
      .mockReturnValue(40);
    try {
      renderDetail(task({ prompt: "Check the list." }));
      await screen.findByText("No runs yet");
      expect(screen.queryByRole("button", { name: "Show all" })).toBeNull();
    } finally {
      client.mockRestore();
      scroll.mockRestore();
    }
  });

  test("a short history shows its count and no pager", async () => {
    renderDetail(task(), { runs: [run()] });
    await screen.findByTestId("scheduled-run-row");
    expect(screen.getByTestId("scheduled-task-runs").textContent).toBe("1 run");
    expect(
      screen.queryByRole("navigation", { name: "Run history pages" }),
    ).toBeNull();
  });

  test("a history longer than a page shows no page-sized count, and pages", async () => {
    const runs = Array.from({ length: 51 }, (_, index) =>
      run({ id: `task-run-${String(index).padStart(20, "0")}` }),
    );
    renderDetail(task(), { runs });
    await screen.findAllByTestId("scheduled-run-row");
    expect(screen.getAllByTestId("scheduled-run-row")).toHaveLength(50);
    expect(screen.queryByTestId("scheduled-task-runs")).toBeNull();
    expect(
      screen.getByRole("navigation", { name: "Run history pages" }),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Older runs" })).toHaveProperty(
      "disabled",
      false,
    );
  });

  test("an older history page never moves the pause notice to an earlier stop or miss", async () => {
    // Page 1 is the latest 50 runs plus one; page 2 holds an earlier stop
    // and an earlier miss, neither of which made the current pause.
    const latest = [
      run({
        id: "task-run-current0000000000",
        run_id: "run-current",
        thread_id: "thread-current",
        stop_requested_run_id: "run-current",
        status: "unmet",
        error: "blocked:missing_evidence",
        started_at: "2026-10-05T12:21:55+00:00",
      }),
      ...Array.from({ length: 50 }, (_, index) =>
        run({ id: `task-run-${String(index).padStart(20, "0")}` }),
      ),
    ];
    const older = [
      run({
        id: "task-run-old00000000000000",
        run_id: "run-old",
        thread_id: "thread-old",
        stop_requested_run_id: "run-old",
        status: "unmet",
        error: "no_verdict",
        summary: "An earlier miss",
        started_at: "2026-10-01T12:21:55+00:00",
      }),
    ];
    for (const lastError of [
      "stopped by the agent in run run-current",
      // contracts/scheduled_goal_notes_contract.json auto_pause_last_error
      "paused after 3 unmet scheduled goal runs",
    ]) {
      fetchRuns.mockClear();
      const view = renderDetail(
        task({
          status: "paused",
          goal_objective: "every item is checked",
          last_error: lastError,
          last_run_id: "run-current",
          last_run_at: "2026-10-05T12:21:55+00:00",
        }),
        { runs: (offset) => (offset === 0 ? latest : older) },
      );
      const notice = await screen.findByTestId("scheduled-task-outcome");
      await waitFor(() =>
        expect(
          notice.querySelector('a[href*="thread-current"]'),
        ).not.toBeNull(),
      );
      const before = notice.textContent;
      // The notice shares the latest page's request.
      expect(
        fetchRuns.mock.calls.filter(([, options]) => options.offset === 0),
      ).toHaveLength(1);
      fireEvent.click(screen.getByRole("button", { name: "Older runs" }));
      await screen.findByText("An earlier miss");
      // The notice still reads the latest page: same words, same run.
      expect(notice.textContent).toBe(before);
      expect(notice.querySelector('a[href*="thread-current"]')).not.toBeNull();
      expect(notice.querySelector('a[href*="thread-old"]')).toBeNull();
      // An older page does not refresh, not even the latest page behind the
      // notice: reconnecting or refocusing fetches nothing.
      window.dispatchEvent(new Event("offline"));
      window.dispatchEvent(new Event("online"));
      document.dispatchEvent(new Event("visibilitychange"));
      await new Promise((resolve) => setTimeout(resolve, 50));
      expect(
        fetchRuns.mock.calls.filter(([, options]) => options.offset === 0),
      ).toHaveLength(1);
      view.unmount();
    }
  });

  test("an auto-pause quotes one sentence of the run's summary, punctuated once", async () => {
    renderDetail(
      task({
        status: "paused",
        goal_objective: "清单全部勾完",
        // contracts/scheduled_goal_notes_contract.json auto_pause_last_error
        last_error: "paused after 3 unmet scheduled goal runs",
      }),
      {
        locale: "zh-CN",
        runs: [
          run({
            status: "unmet",
            summary: "清单里还有 3 项没勾（负责人：赵宁）。明天再检查。",
          }),
        ],
      },
    );
    const notice = await screen.findByTestId("scheduled-task-outcome");
    await waitFor(() =>
      expect(notice.textContent).toContain(
        "最近一次的原因：清单里还有 3 项没勾（负责人：赵宁）。恢复后计数不会清零",
      ),
    );
    expect(notice.textContent).not.toContain("。。");
    expect(notice.textContent).not.toContain("明天再检查");
  });

  test("a task finished by its run limit is told to raise or remove that limit", async () => {
    renderDetail(
      task({
        status: "completed",
        next_run_at: null,
        max_runs: 5,
        automatic_runs_used: 5,
        end_at: "2099-12-31T10:00:00Z",
      }),
    );
    const notice = await screen.findByTestId("scheduled-task-outcome");
    expect(notice.textContent).toContain(
      "To keep it running, raise the run limit or remove it, then resume.",
    );
    expect(notice.textContent).not.toContain("later end time");
  });

  test.each([
    ["en-US", "Waiting for a free slot"],
    ["zh-CN", "正在等待空闲位置"],
  ] as const)(
    "a queued run reads as waiting for a free slot (%s)",
    async (locale, text) => {
      renderDetail(task({ active_run_status: "queued" }), {
        locale,
        runs: [
          run({
            status: "queued",
            run_id: null,
            finished_at: null,
            run_number: null,
            total_tokens: null,
            summary: null,
          }),
        ],
      });
      const row = await screen.findByTestId("scheduled-run-row");
      expect(row.textContent).toContain(text);
      expectNoRawIdentifiers(row);
    },
  );
});
