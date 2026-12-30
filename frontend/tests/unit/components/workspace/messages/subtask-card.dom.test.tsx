import type { Message } from "@langchain/langgraph-sdk";
import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { useEffect, useMemo, useState } from "react";

import { SubtaskCard } from "@/components/workspace/messages/subtask-card";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { fetchSubtaskSteps } from "@/core/tasks/api";
import {
  SubtasksProvider,
  useSubtaskContext,
  useUpdateSubtask,
} from "@/core/tasks/context";
import { liveSubtaskKey } from "@/core/tasks/lifecycle";
import {
  collectRenderedSubtasks,
  getSubtaskKey,
  resolveRenderedSubtask,
} from "@/core/tasks/subtask-render";
import type { Subtask } from "@/core/tasks/types";

import { FlipDisplay as StaticFlipDisplay } from "../../../helpers/flip-display";

rs.mock("@/components/workspace/flip-display", () => ({
  FlipDisplay: (props: Parameters<typeof StaticFlipDisplay>[0]) => (
    <StaticFlipDisplay {...props} />
  ),
}));

rs.mock("@/core/tasks/api", () => ({ fetchSubtaskSteps: rs.fn() }));

afterEach(() => {
  cleanup();
  rs.mocked(fetchSubtaskSteps).mockReset();
  rs.clearAllMocks();
});

function setup(history = false, { allowLive = true, rejoining = false } = {}) {
  const key = getSubtaskKey("message-1", "group-1", 0, "task-1");
  let markAmbiguous: () => void;
  let changeRun: (run: string) => void;
  let finishTask: (status: "completed" | "failed") => void;
  let completeArguments: () => void;
  let publish: ReturnType<typeof useUpdateSubtask>;
  let readTask: () => Subtask;
  function Messages() {
    const [ambiguous, setAmbiguous] = useState(false);
    const [runId, setRunId] = useState("run-1");
    const [result, setResult] = useState<Message>();
    const [args, setArgs] = useState({ description: "Res", prompt: "" });
    const update = useUpdateSubtask();
    const { tasksRef } = useSubtaskContext();
    const rendered = useMemo(
      () =>
        collectRenderedSubtasks(
          [
            {
              id: "group-1",
              type: "assistant:subagent",
              messages: [
                {
                  type: "ai",
                  id: "message-1",
                  content: "",
                  tool_calls: [
                    {
                      id: "task-1",
                      name: "task",
                      args: { subagent_type: "researcher", ...args },
                    },
                  ],
                } as Message,
                ...(result ? [result] : []),
              ],
            },
          ],
          { isLoading: !rejoining },
          "Subtask failed",
          "Subtask",
        ),
      [args, result],
    );
    useEffect(() => {
      for (const task of rendered.updates) update(task);
    }, [rendered, update]);
    useEffect(() => {
      markAmbiguous = () => setAmbiguous(true);
      changeRun = setRunId;
      finishTask = (status) =>
        setResult({
          type: "tool",
          name: "task",
          tool_call_id: "task-1",
          content: "",
          additional_kwargs: {
            subagent_status: status,
            subagent_result_brief: "Signed report",
            subagent_token_usage: {
              input_tokens: 90,
              output_tokens: 10,
              total_tokens: 100,
            },
          },
        });
      publish = update;
      readTask = () =>
        resolveRenderedSubtask(
          tasksRef.current[liveSubtaskKey("task-1")],
          tasksRef.current[key],
        )!;
      completeArguments = () => {
        update({ id: liveSubtaskKey("task-1"), modelName: "test-model" });
        setArgs({
          description: "Research the topic",
          prompt: "Find and compare reliable sources",
        });
      };
    }, [update, tasksRef]);
    return (
      <SubtaskCard
        taskId="task-1"
        allowLegacyLive={allowLive && !ambiguous}
        dispatchMessageId="message-1"
        allowLegacySteps={!ambiguous}
        threadId={history ? "thread-1" : undefined}
        runId={history ? runId : undefined}
        isLoading={!result && !rejoining}
        fallbackTask={rendered.byGroup.get(0)!.get("task-1")!.task}
        resultMessage={result}
      />
    );
  }
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(["models"], {
    models: [],
    token_usage: { enabled: true },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <I18nContext.Provider
        value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
      >
        <SubtasksProvider>
          <Messages />
        </SubtasksProvider>
      </I18nContext.Provider>
    </QueryClientProvider>,
  );
  return {
    ...view,
    markAmbiguous: () => markAmbiguous(),
    changeRun: (run: string) => changeRun(run),
    finishTask: (status: "completed" | "failed") => finishTask(status),
    complete: () => completeArguments!(),
    publish: (task: Partial<Subtask> & { id: string }) =>
      publish!({ ...task, id: liveSubtaskKey(task.id) }),
    read: () => readTask!(),
  };
}

describe("SubtaskCard message synchronization", () => {
  const read = {
    kind: "tool" as const,
    message_index: 1,
    tool_name: "read_file",
    text: "",
  };
  const write = { ...read, message_index: 2, tool_name: "write_file" };

  function pendingBackfill() {
    let finish!: (steps: NonNullable<Subtask["steps"]>) => void;
    rs.mocked(fetchSubtaskSteps).mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    return finish;
  }

  it("replaces cached steps when history identifies a different execution run", async () => {
    rs.mocked(fetchSubtaskSteps)
      .mockResolvedValueOnce([read])
      .mockResolvedValueOnce([write]);
    const view = setup(true);
    fireEvent.click(screen.getByRole("button"));
    await screen.findByText("read_file");
    await act(async () => view.changeRun("run-2"));
    expect(fetchSubtaskSteps).toHaveBeenLastCalledWith(
      "thread-1",
      "run-2",
      "task-1",
      { dispatchMessageId: "message-1", allowLegacy: true },
    );
    expect(screen.getByText("write_file")).toBeTruthy();
    expect(screen.queryByText("read_file")).toBeNull();
  });

  it("ignores the dispatch run's late page after approval moves execution", async () => {
    const latePage = pendingBackfill();
    rs.mocked(fetchSubtaskSteps).mockResolvedValueOnce([write]);
    const view = setup(true);
    const button = screen.getByRole("button");
    fireEvent.click(button);
    await act(async () => {
      view.changeRun("run-2");
      view.finishTask("completed");
    });
    await screen.findByText("write_file");
    await act(async () => latePage([read]));
    expect(screen.queryByText("read_file")).toBeNull();
    expect(screen.getByText("write_file")).toBeTruthy();
    expect(screen.getByText("Signed report")).toBeTruthy();
    fireEvent.click(button);
    expect(button.textContent).toContain("Subtask completed");
    expect(button.textContent).toContain("100 Tokens");
  });

  it("refreshes partial history once when a reused task ID finishes", async () => {
    rs.mocked(fetchSubtaskSteps)
      .mockResolvedValueOnce([read])
      .mockResolvedValueOnce([read, write]);
    const view = setup(true, { allowLive: false });
    const button = screen.getByRole("button");
    fireEvent.click(button);
    await screen.findByText("read_file");
    act(() => view.publish({ id: "task-1", steps: [write] }));
    expect(screen.queryByText("write_file")).toBeNull();
    await act(async () => view.finishTask("completed"));
    expect(screen.getByText("write_file")).toBeTruthy();
    fireEvent.click(button);
    fireEvent.click(button);
    expect(screen.getAllByText("read_file")).toHaveLength(1);
    expect(screen.getByText("write_file")).toBeTruthy();
    expect(fetchSubtaskSteps).toHaveBeenCalledTimes(2);
    expect(fetchSubtaskSteps).toHaveBeenLastCalledWith(
      "thread-1",
      "run-1",
      "task-1",
      { dispatchMessageId: "message-1", allowLegacy: true },
    );
  });

  it("ignores a late partial read and refreshes on re-expansion after failure", async () => {
    const finish = pendingBackfill();
    rs.mocked(fetchSubtaskSteps).mockResolvedValueOnce([write]);
    const view = setup(true, { allowLive: false, rejoining: true });
    const button = screen.getByRole("button");
    expect(button.textContent).toContain("Subtask failed");
    fireEvent.click(button);
    fireEvent.click(button);
    act(() => view.finishTask("failed"));
    expect(fetchSubtaskSteps).toHaveBeenCalledTimes(1);
    fireEvent.click(button);
    await screen.findByText("write_file");
    await act(async () => finish([read]));
    expect(screen.queryByText("read_file")).toBeNull();
  });

  it("drops raw events and a pending backfill when another dispatch reuses the ID", async () => {
    const finish = pendingBackfill();
    rs.mocked(fetchSubtaskSteps).mockResolvedValueOnce([]);
    const view = setup(true);
    const button = screen.getByRole("button");
    fireEvent.click(button);
    fireEvent.click(button);
    act(() => view.complete());
    expect(button.textContent).toContain("test-model");
    act(() => view.markAmbiguous());
    expect(button.textContent).not.toContain("test-model");
    await act(async () =>
      finish([{ kind: "ai", message_index: 1, text: "ambiguous" }]),
    );
    expect(view.read().steps).toBeUndefined();
    await act(async () => view.finishTask("completed"));
    expect(button.textContent).toContain("100 Tokens");
    fireEvent.click(button);
    await screen.findByText("Step history unavailable");
    expect(fetchSubtaskSteps).toHaveBeenCalledTimes(2);
    expect(fetchSubtaskSteps).toHaveBeenLastCalledWith(
      "thread-1",
      "run-1",
      "task-1",
      { dispatchMessageId: "message-1", allowLegacy: false },
    );
    expect(screen.getByText("Signed report")).toBeTruthy();
    expect(view.container.textContent).not.toContain("ambiguous");
  });

  // The collapsed header explains the subagent's latest tool call from the
  // live `task_running` message. Its args are the subagent model's output, so
  // a non-string description must fall back instead of reaching JSX.
  it("explains the running tool call only from string args", () => {
    const view = setup();
    const running = (name: string, args: Record<string, unknown>) =>
      act(() => {
        view.publish({
          id: "task-1",
          status: "in_progress",
          latestMessage: {
            type: "ai",
            id: `child-${name}-${JSON.stringify(args)}`,
            content: "",
            tool_calls: [{ id: "call-1", name, args }],
          },
        });
      });

    for (const description of [
      { text: "Roadmap" },
      [{ type: "text", text: { content: "Roadmap" } }],
      42,
    ]) {
      running("notion_create_database", { description });
      expect(
        screen.getByText('Use "notion_create_database" tool'),
      ).toBeTruthy();
      expect(screen.queryByText(/Roadmap|42/)).toBeNull();
    }

    running("web_search", { query: { text: "Roadmap" } });
    expect(screen.getByText('Use "web_search" tool')).toBeTruthy();

    running("notion_create_database", { description: "Create the roadmap" });
    expect(screen.getByText("Create the roadmap")).toBeTruthy();
  });

  it.each([false, true])(
    "renders forwarded evidence on completion/replay (replay=%s)",
    async (replay) => {
      const id = "a".repeat(32);
      const report = `Answer [citation:Label](#knowledge-source-${id})`;
      const invocation = {
        type: "ai",
        content: "",
        tool_calls: [
          {
            id: "task-1",
            name: "task",
            args: { description: "Research", prompt: "Find sources" },
          },
        ],
      } as unknown as Message;
      const result = {
        type: "tool",
        name: "task",
        tool_call_id: "task-1",
        content: `Task Succeeded\n${report}\nReal retrieved evidence`,
        artifact: {
          knowledge_sources_version: 1,
          knowledge_sources: [
            {
              id,
              provider: "lightrag",
              title: "Retrieved guide",
              excerpt: "Real retrieved evidence",
            },
          ],
        },
      } as unknown as Message;
      const client = new QueryClient();
      client.setQueryData(["models"], {
        models: [],
        token_usage: { enabled: false },
      });
      const draw = (messages: Message[]) => {
        const group = {
          id: "group-1",
          type: "assistant:subagent" as const,
          messages,
        };
        const completed = messages.length > 1;
        return (
          <QueryClientProvider client={client}>
            <I18nContext.Provider
              value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
            >
              <SubtasksProvider>
                <SubtaskCard
                  taskId="task-1"
                  isLoading={!completed}
                  fallbackTask={{
                    id: "task-1",
                    subagent_type: "researcher",
                    description: "Research",
                    prompt: "Find sources",
                    status: completed ? "completed" : "in_progress",
                    result: completed ? report : undefined,
                  }}
                  resultMessage={
                    collectRenderedSubtasks(
                      [group],
                      { isLoading: !completed },
                      "failed",
                      "Subtask",
                    )
                      .byGroup.get(0)
                      ?.get("task-1")?.resultMessage
                  }
                />
              </SubtasksProvider>
            </I18nContext.Provider>
          </QueryClientProvider>
        );
      };
      const messages = replay
        ? (JSON.parse(JSON.stringify([invocation, result])) as Message[])
        : [invocation];
      const view = render(draw(messages));
      fireEvent.click(screen.getByRole("button", { name: /Research/ }));
      if (!replay) view.rerender(draw([invocation, result]));
      const citation = await screen.findByRole("button", {
        name: "Retrieved guide",
      });
      fireEvent.focus(citation);
      expect(await screen.findByText("Real retrieved evidence")).toBeTruthy();
      expect(view.container.textContent).not.toContain("unavailable");
      // A different task or non-evidence content must not authorize the report.
      view.rerender(
        draw([
          invocation,
          { ...result, tool_call_id: "other-task" } as Message,
        ]),
      );
      expect(
        screen.queryByRole("button", { name: "Retrieved guide" }),
      ).toBeNull();
      view.rerender(
        draw([invocation, { ...result, content: "No evidence" } as Message]),
      );
      expect(
        screen.queryByRole("button", { name: "Retrieved guide" }),
      ).toBeNull();
      // The final report text is unchanged when its evidence becomes available.
      view.rerender(draw([invocation, result]));
      expect(
        await screen.findByRole("button", { name: "Retrieved guide" }),
      ).toBeTruthy();
    },
  );
  it("merges a delayed history backfill with live steps after argument synchronization", async () => {
    let finishBackfill!: (steps: NonNullable<Subtask["steps"]>) => void;
    rs.mocked(fetchSubtaskSteps).mockImplementation(
      () =>
        new Promise((resolve) => {
          finishBackfill = resolve;
        }),
    );
    const view = setup(true);
    fireEvent.click(screen.getByRole("button"));
    expect(fetchSubtaskSteps).toHaveBeenCalledWith(
      "thread-1",
      "run-1",
      "task-1",
      { dispatchMessageId: "message-1", allowLegacy: true },
    );
    const live = {
      kind: "tool" as const,
      message_index: 2,
      text: "live",
      tool_name: "web_search",
    };
    const historical = {
      kind: "tool" as const,
      message_index: 1,
      text: "history",
      tool_name: "read_file",
    };
    await act(async () => view.publish({ id: "task-1", steps: [live] }));
    await act(async () => view.complete());
    await act(async () => finishBackfill([historical]));
    expect(view.read().steps).toEqual([historical, live]);
    expect(view.container.textContent).toContain("read_file");
    expect(view.container.textContent).toContain("web_search");
    expect(view.container.textContent).toContain(
      "Find and compare reliable sources",
    );
  });

  it("keeps full live steps when a delayed backfill contains truncated copies", async () => {
    let finishBackfill!: (steps: NonNullable<Subtask["steps"]>) => void;
    rs.mocked(fetchSubtaskSteps).mockImplementation(
      () =>
        new Promise((resolve) => {
          finishBackfill = resolve;
        }),
    );
    const view = setup(true);
    fireEvent.click(screen.getByRole("button"));
    expect(fetchSubtaskSteps).toHaveBeenCalledWith(
      "thread-1",
      "run-1",
      "task-1",
      { dispatchMessageId: "message-1", allowLegacy: true },
    );
    const historical = {
      kind: "tool" as const,
      message_index: 1,
      text: "history",
      tool_name: "read_file",
    };
    const live = {
      kind: "ai" as const,
      message_index: 2,
      text: `${"x".repeat(8192)} live reasoning tail`,
      tool_calls: [{ name: "web_search", args: { query: "sources" } }],
    };
    await act(async () => view.publish({ id: "task-1", steps: [live] }));
    expect(view.container.textContent).toContain("live reasoning tail");

    // Persisted steps are bounded; a late response must only fill missing indices.
    await act(async () =>
      finishBackfill([
        historical,
        { ...live, text: live.text.slice(0, 8192), truncated: true },
      ]),
    );
    expect(view.read().steps).toEqual([historical, live]);
    expect(screen.getAllByText("read_file")).toHaveLength(1);
    expect(view.container.textContent).toContain("live reasoning tail");
  });

  it("updates the folded title when final arguments and task_started arrive together", async () => {
    const view = setup();
    expect(screen.getByRole("button").textContent).toContain("Res");
    await act(async () => view.complete());
    expect(view.read().description).toBe("Research the topic");
    expect(screen.getByRole("button").textContent).toContain(
      "Research the topic",
    );
    expect(view.container.textContent).toContain("test-model");
  });

  it("updates an already-expanded prompt without another event or click", async () => {
    const view = setup();
    fireEvent.click(screen.getByRole("button"));
    await act(async () => view.complete());
    expect(view.read().prompt).toBe("Find and compare reliable sources");
    expect(view.container.textContent).toContain(
      "Find and compare reliable sources",
    );
    expect(screen.getByRole("button").textContent).toContain(
      "Research the topic",
    );
  });

  it("preserves live steps, usage and terminal state while completing arguments", async () => {
    const view = setup();
    const step = {
      kind: "tool" as const,
      message_index: 1,
      text: "Collected sources",
      tool_name: "web_search",
      truncated: false,
    };
    const usage = { inputTokens: 800, outputTokens: 200, totalTokens: 1000 };
    await act(async () => view.publish({ id: "task-1", steps: [step], usage }));
    await act(async () =>
      view.publish({
        id: "task-1",
        status: "completed",
        result: "Finished research",
      }),
    );
    await act(async () => view.complete());
    expect(screen.getByRole("button").textContent).toContain(
      "Research the topic",
    );
    expect(view.container.textContent).toContain("Subtask completed");
    expect(view.container.textContent).toContain("1,000 Tokens");
    expect(view.container.textContent).not.toContain("Running subtask");
    fireEvent.click(screen.getByRole("button"));
    expect(view.container.textContent).toContain("web_search");
    expect(view.container.textContent).toContain("Finished research");
    expect(view.read()).toMatchObject({
      status: "completed",
      steps: [step],
      usage,
    });
  });
});
