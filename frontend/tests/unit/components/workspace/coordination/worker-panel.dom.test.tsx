import type { Message } from "@langchain/langgraph-sdk";
import { afterEach, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import {
  lazy,
  Suspense,
  useState,
  type ComponentProps,
  type ComponentType,
  type ReactNode,
} from "react";

import { TooltipProvider } from "@/components/ui/tooltip";
import { ArtifactTrigger } from "@/components/workspace/artifacts/artifact-trigger";
import {
  ArtifactsProvider,
  useArtifacts,
} from "@/components/workspace/artifacts/context";
import { ChatBox } from "@/components/workspace/chats/chat-box";
import { BackgroundTaskReceiptCard } from "@/components/workspace/coordination/background-task-receipt";
import {
  useWorkerPanel,
  WorkerPanelProvider,
} from "@/components/workspace/coordination/context";
import {
  SessionRelationsCard,
  ThreadWorkersTrigger,
} from "@/components/workspace/coordination/session-relations-card";
import { WorkerThreadPanel } from "@/components/workspace/coordination/worker-thread-panel";
import { MessageList as RealMessageList } from "@/components/workspace/messages/message-list";
import { ArtifactDraftsProvider } from "@/core/artifacts/draft-context";
import {
  COORDINATION_TASKS_QUERY_KEY,
  useCoordinationTask,
  type TaskSummary,
} from "@/core/coordination";
import { I18nProvider } from "@/core/i18n/context";
import type { HitlApprovalRequest } from "@/core/messages/human-input";

const mocks = rs.hoisted(() => ({
  input: rs.fn(),
  cancel: rs.fn(),
  approvalRequests: [] as HitlApprovalRequest[],
  submitHitlApproval: rs.fn(),
  getTask: rs.fn(() => new Promise<TaskSummary>(() => undefined)),
  liveMessages: [] as Message[],
  streamApproval: false,
  resume: rs.fn(),
  messages: rs.fn(),
  stream: rs.fn(),
  sidecar: null as { open: boolean; close: () => void } | null,
}));

rs.mock("next/navigation", () => ({
  usePathname: () => "/workspace/chats/parent",
  useSearchParams: () => new URLSearchParams(),
  useRouter: () => ({ push: rs.fn(), replace: rs.fn(), refresh: rs.fn() }),
}));
rs.mock("next/dynamic", () => ({
  default: (load: () => Promise<ComponentType>) => {
    const Panel = lazy(async () => ({ default: await load() }));
    return () => (
      <Suspense>
        <Panel />
      </Suspense>
    );
  },
}));
rs.mock("@/components/workspace/flip-display", () => ({
  FlipDisplay: ({ children }: { children: ReactNode }) => children,
}));
rs.mock("@/components/ui/sidebar", () => ({
  useSidebar: () => ({ setOpen: () => undefined }),
}));
rs.mock("@/components/workspace/artifacts/artifact-file-detail", () => ({
  ArtifactFileDetail: () => <div>Parent artifact detail</div>,
}));
rs.mock("@/components/workspace/artifacts/artifact-file-list", () => ({
  ArtifactFileList: () => <div>Parent artifact list</div>,
}));
rs.mock("@/components/workspace/sidecar/sidecar-panel", () => ({
  SidecarPanel: () => <div>Sidecar content</div>,
}));
rs.mock("@/components/workspace/sidecar/context", () => ({
  useMaybeSidecar: () => mocks.sidecar,
}));
rs.mock("@/components/workspace/messages/context", () => ({
  useThread: () => ({ thread: { messages: [], values: {} } }),
  ThreadContext: {
    Provider: ({ children }: { children: ReactNode }) => children,
  },
}));
rs.mock("@/core/auth/AuthProvider", () => ({
  useAuth: () => ({ user: { permissions: ["runs:create", "runs:cancel"] } }),
}));
rs.mock("@/core/threads/hooks", () => ({
  threadHistoryQueryKey: (id: string) => ["thread-messages", id],
  useThreadMetadata: () => ({ isLoading: false }),
  useThreadStream: (options: unknown) => {
    mocks.stream(options);
    return {
      thread: {
        messages: mocks.liveMessages,
        values: {},
        isLoading: mocks.liveMessages.length > 0,
        getMessagesMetadata: () => undefined,
      },
      isStreamActive: mocks.liveMessages.length > 0,
      approvalRequests: mocks.approvalRequests,
      submitHitlApproval: mocks.submitHitlApproval,
      hasPendingApproval: mocks.streamApproval,
    };
  },
}));
rs.mock("@/components/workspace/messages", () => ({
  MessageList: (props: ComponentProps<typeof RealMessageList>) => {
    mocks.messages(props);
    return props.thread.messages.length || props.approvalRequests?.length ? (
      <RealMessageList {...props} />
    ) : (
      <div>Worker messages</div>
    );
  },
}));
rs.mock("@/core/coordination/api", () => ({
  cancelCoordinationTask: mocks.cancel,
  submitCoordinationInput: mocks.input,
  resumeCoordinationTask: mocks.resume,
  getCoordinationTask: mocks.getTask,
  coordinationArtifactUrl: (task: string, artifact: string) =>
    `/api/coordination/tasks/${task}/artifacts/${artifact}`,
}));

function worker(
  id: string,
  status: TaskSummary["task"]["status"],
  waiting = false,
): TaskSummary {
  return {
    task: {
      id,
      title: id,
      parent_thread_id: "parent",
      parent_run_id: "run",
      objective: id,
      status,
      revision: 1,
      updated_at: "2026-11-01T12:00:00Z",
    },
    execution: {
      id: "run",
      status,
      run_id: "run",
      pause_kind: waiting ? "clarification" : null,
      artifacts: [],
    },
    assignment: { assistant_id: "lead_agent", thread_id: `coord-worker-${id}` },
    waiting_for_input: waiting,
    authorization_required: false,
  };
}

function Providers({ children }: { children: ReactNode }) {
  const [client] = useState(
    () => new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  );
  return (
    <QueryClientProvider client={client}>
      <I18nProvider initialLocale="en-US">
        <ArtifactDraftsProvider>
          <TooltipProvider>
            <ArtifactsProvider>{children}</ArtifactsProvider>
          </TooltipProvider>
        </ArtifactDraftsProvider>
      </I18nProvider>
    </QueryClientProvider>
  );
}

function Selection() {
  const { open, selectedTaskId } = useWorkerPanel();
  return <output>{open ? selectedTaskId : "closed"}</output>;
}

function setViewportWidth(width: number) {
  (
    window as typeof window & {
      happyDOM: { setViewport: (viewport: { width: number }) => void };
    }
  ).happyDOM.setViewport({ width });
}

afterEach(() => {
  cleanup();
  setViewportWidth(1024);
  window.sessionStorage.clear();
  rs.clearAllMocks();
  mocks.sidecar = null;
  mocks.liveMessages = [];
  mocks.streamApproval = false;
  mocks.approvalRequests = [];
  mocks.getTask.mockReset();
  mocks.getTask.mockImplementation(() => new Promise(() => undefined));
});

it("hides the relation controls on empty conversations and separates waiting from previous workers", () => {
  const setup = (tasks: TaskSummary[]) => (
    <Providers>
      <WorkerPanelProvider tasks={tasks} onOpen={() => undefined}>
        <SessionRelationsCard />
        <ThreadWorkersTrigger />
        <Selection />
      </WorkerPanelProvider>
    </Providers>
  );
  const view = render(setup([]));
  expect(
    screen.queryByRole("button", { name: "Session relations" }),
  ).toBeNull();
  view.rerender(
    setup([
      worker("Earlier", "succeeded"),
      worker("Needs answer", "running", true),
    ]),
  );
  fireEvent.click(
    screen.getByRole("button", { name: "Needs answer · Waiting for input" }),
  );
  expect(screen.getByRole("status").textContent).toBe("Needs answer");
  fireEvent.click(screen.getByRole("button", { name: "Previous agents" }));
  expect(
    screen.queryByRole("button", { name: "Earlier · Completed" }),
  ).toBeNull();
});

it("opens a worker from its inline receipt and shows the current status", () => {
  render(
    <Providers>
      <WorkerPanelProvider
        tasks={[worker("Review", "succeeded")]}
        onOpen={() => undefined}
      >
        <BackgroundTaskReceiptCard
          receipt={{ taskId: "Review", title: "Review", status: "running" }}
        />
        <Selection />
      </WorkerPanelProvider>
    </Providers>,
  );
  fireEvent.click(
    screen.getByRole("button", { name: /Review Completed View/ }),
  );
  expect(screen.getByRole("status").textContent).toBe("Review");
});

it("uses the original worker thread and lets the composer send a follow-up after completion", async () => {
  mocks.input.mockResolvedValue({ sequence: 2 });
  const done = worker("Review", "succeeded");
  render(
    <Providers>
      <WorkerPanelProvider tasks={[done]} onOpen={() => undefined}>
        <ThreadWorkersTrigger />
        <WorkerThreadPanel />
      </WorkerPanelProvider>
    </Providers>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Session relations" }));
  expect(screen.getByText("Worker messages")).toBeDefined();
  expect(mocks.stream).toHaveBeenCalledWith(
    expect.objectContaining({
      threadId: "coord-worker-Review",
      hiddenFromThreadLists: true,
    }),
  );
  expect(
    screen
      .getByRole("link", { name: "Open full conversation" })
      .getAttribute("href"),
  ).toBe("/workspace/chats/coord-worker-Review");
  expect(screen.queryByText("Artifacts")).toBeNull();
  fireEvent.change(
    screen.getByRole("textbox", { name: "Message this worker" }),
    { target: { value: "Revise this" } },
  );
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() =>
    expect(mocks.input).toHaveBeenCalledWith("Review", {
      requestId: expect.any(String),
      content: "Revise this",
    }),
  );
});

it("uses the resume route when the worker asks for clarification", async () => {
  mocks.resume.mockResolvedValue({});
  render(
    <Providers>
      <WorkerPanelProvider
        tasks={[worker("Review", "running", true)]}
        onOpen={() => undefined}
      >
        <ThreadWorkersTrigger />
        <WorkerThreadPanel />
      </WorkerPanelProvider>
    </Providers>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Session relations" }));
  fireEvent.change(
    screen.getByRole("textbox", { name: "Message this worker" }),
    { target: { value: "West" } },
  );
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() =>
    expect(mocks.resume).toHaveBeenCalledWith("Review", {
      requestId: expect.any(String),
      value: "West",
    }),
  );
});

it("cancels the selected worker using its current revision and refreshes the status", async () => {
  const task = worker("Review", "running");
  task.task.revision = 7;
  const cancelled = worker("Review", "cancelled");
  mocks.getTask.mockResolvedValue(task);
  mocks.cancel.mockImplementationOnce(async () => {
    mocks.getTask.mockResolvedValue(cancelled);
    return cancelled.task;
  });
  render(
    <Providers>
      <WorkerPanelProvider tasks={[task]} onOpen={() => undefined}>
        <ThreadWorkersTrigger />
        <WorkerThreadPanel />
      </WorkerPanelProvider>
    </Providers>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Session relations" }));
  await waitFor(() => expect(mocks.getTask).toHaveBeenCalled());
  fireEvent.click(screen.getByRole("button", { name: "Cancel worker" }));
  await screen.findByText("Cancelled");
  expect(mocks.cancel).toHaveBeenCalledExactlyOnceWith("Review", 7);
  expect(screen.queryByRole("button", { name: "Cancel worker" })).toBeNull();
});

it("switches between the worker and sidecar in ChatBox's mobile sheet", async () => {
  setViewportWidth(500);
  function Chat() {
    const [sidecar, setSidecar] = useState(true);
    mocks.sidecar = { open: sidecar, close: () => setSidecar(false) };
    return (
      <ChatBox threadId="parent" workerTasks={[worker("Review", "queued")]}>
        <ThreadWorkersTrigger />
        <button type="button" onClick={() => setSidecar(true)}>
          Open sidecar
        </button>
      </ChatBox>
    );
  }
  render(
    <Providers>
      <Chat />
    </Providers>,
  );
  expect(screen.getByRole("heading", { name: "Sidecar" })).toBeDefined();
  fireEvent.click(screen.getByLabelText("Session relations"));
  expect(
    await screen.findByRole("heading", { name: "Session relations" }),
  ).toBeDefined();
  fireEvent.click(screen.getByText("Open sidecar"));
  expect(await screen.findByRole("heading", { name: "Sidecar" })).toBeDefined();
});

it("shows the worker's failure reason above its messages", () => {
  const task = worker("Review", "failed");
  task.execution!.error = "Stopped: model_length_capped";
  render(
    <Providers>
      <WorkerPanelProvider tasks={[task]} onOpen={() => undefined}>
        <ThreadWorkersTrigger />
        <WorkerThreadPanel />
      </WorkerPanelProvider>
    </Providers>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Session relations" }));
  const alert = screen.getByRole("alert");
  expect(alert.textContent).toBe("Stopped: model_length_capped");
  expect(
    alert.compareDocumentPosition(screen.getByText("Worker messages")) &
      Node.DOCUMENT_POSITION_FOLLOWING,
  ).toBeTruthy();
});

it.each(["durable", "live"] as const)(
  "locks free text during a %s worker approval",
  (source) => {
    const task = worker("Review", "running", true);
    if (source === "durable") {
      task.execution!.pending_input = { kind: "hitl_approval" };
    } else {
      mocks.streamApproval = true;
    }
    render(
      <Providers>
        <WorkerPanelProvider tasks={[task]} onOpen={() => undefined}>
          <ThreadWorkersTrigger />
          <WorkerThreadPanel />
        </WorkerPanelProvider>
      </Providers>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Session relations" }));
    const input = screen.getByRole<HTMLTextAreaElement>("textbox", {
      name: "Message this worker",
    });
    expect(input.disabled).toBe(true);
    expect(input.placeholder).toBe(
      "Review the tool approval above to continue.",
    );
    expect(
      screen.getByRole<HTMLButtonElement>("button", { name: "Send" }).disabled,
    ).toBe(true);
  },
);

it.each(["durable", "live"] as const)(
  "submits %s worker approvals through the matching transport",
  async (transport) => {
    const task = worker("Review", "running", true);
    const request: HitlApprovalRequest = {
      version: 1,
      kind: "hitl_approval",
      request_id: "hitl_approval:worker:call-1",
      actions: [
        {
          tool_call_id: "call-1",
          tool_name: "write_file",
          args_summary: "Save the review",
          request_id: "hitl_approval:worker:call-1",
        },
      ],
      allowed_decisions: ["approve", "reject"],
      pending_tool_call_ids: ["call-1"],
      ...(transport === "live" ? { transport } : {}),
    };
    mocks.approvalRequests = [request];
    mocks.streamApproval = true;
    mocks.resume.mockResolvedValue({});
    mocks.submitHitlApproval.mockResolvedValue(true);

    render(
      <Providers>
        <WorkerPanelProvider tasks={[task]} onOpen={() => undefined}>
          <ThreadWorkersTrigger />
          <WorkerThreadPanel />
        </WorkerPanelProvider>
      </Providers>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Session relations" }));
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    fireEvent.click(screen.getByRole("button", { name: "Submit decisions" }));

    const responses = [
      expect.objectContaining({ tool_call_id: "call-1", option_id: "approve" }),
    ];
    if (transport === "live") {
      await waitFor(() =>
        expect(mocks.submitHitlApproval).toHaveBeenCalledExactlyOnceWith(
          "coord-worker-Review",
          request,
          responses,
        ),
      );
      expect(mocks.resume).not.toHaveBeenCalled();
    } else {
      await waitFor(() =>
        expect(mocks.resume).toHaveBeenCalledExactlyOnceWith("Review", {
          requestId: expect.any(String),
          value: { responses },
        }),
      );
      expect(mocks.submitHitlApproval).not.toHaveBeenCalled();
    }
  },
);

it("opens an inherited worker receipt in a branch", async () => {
  mocks.getTask.mockResolvedValue(worker("Historical", "succeeded"));
  render(
    <Providers>
      <WorkerPanelProvider tasks={[]} onOpen={() => undefined}>
        <BackgroundTaskReceiptCard
          receipt={{
            taskId: "Historical",
            title: "Historical",
            status: "succeeded",
          }}
        />
        <WorkerThreadPanel />
      </WorkerPanelProvider>
    </Providers>,
  );
  fireEvent.click(
    screen.getByRole("button", { name: /Historical Completed View/ }),
  );
  const panel = await screen.findByRole("region", { name: "Historical" });
  expect(panel.textContent).toContain("Worker messages");
});

it("keeps streaming worker writes and tool clicks out of the parent Files panel", async () => {
  setViewportWidth(500);
  mocks.liveMessages = [
    {
      id: "write-call",
      type: "ai",
      content: "",
      tool_calls: [
        {
          id: "write",
          name: "write_file",
          args: {
            path: "/mnt/user-data/outputs/worker.md",
            description: "Writing worker file",
          },
        },
      ],
    } as Message,
  ];

  function ParentFiles() {
    const { open, selectedArtifact, setArtifacts } = useArtifacts();
    return (
      <>
        <button
          type="button"
          onClick={() => setArtifacts(["/mnt/user-data/outputs/parent.md"])}
        >
          Seed parent files
        </button>
        <output data-testid="parent-artifacts">
          {open ? "open" : "closed"} {selectedArtifact ?? ""}
        </output>
        <ArtifactTrigger />
      </>
    );
  }
  render(
    <Providers>
      <ChatBox threadId="parent" workerTasks={[worker("Review", "running")]}>
        <ParentFiles />
        <ThreadWorkersTrigger />
      </ChatBox>
    </Providers>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Seed parent files" }));
  fireEvent.click(screen.getByRole("button", { name: "Session relations" }));
  const tool = await screen.findByText("Writing worker file");
  await act(async () => new Promise((resolve) => setTimeout(resolve, 120)));
  expect(screen.getByRole("region", { name: "Review" })).toBeTruthy();
  expect(screen.getByTestId("parent-artifacts").textContent?.trim()).toBe(
    "closed",
  );

  fireEvent.click(tool);
  expect(screen.getByTestId("parent-artifacts").textContent?.trim()).toBe(
    "closed",
  );
  expect(screen.getByRole("region", { name: "Review" })).toBeTruthy();

  fireEvent.click(screen.getByTestId("artifact-trigger"));
  expect(await screen.findByRole("dialog", { name: "Artifacts" })).toBeTruthy();
  expect(screen.getByTestId("parent-artifacts").textContent).toContain("open");
  expect(screen.queryByRole("region", { name: "Review" })).toBeNull();
});

it("invalidates a missing receipt once across message remounts", () => {
  const client = new QueryClient();
  const invalidate = rs.spyOn(client, "invalidateQueries");
  const present = worker("Present", "succeeded");
  function Receipt({ showMissing }: { showMissing: boolean }) {
    return (
      <QueryClientProvider client={client}>
        <I18nProvider initialLocale="en-US">
          <WorkerPanelProvider tasks={[present]} onOpen={() => undefined}>
            <BackgroundTaskReceiptCard
              receipt={{
                taskId: "Present",
                title: "Present",
                status: "succeeded",
              }}
            />
            {showMissing && (
              <BackgroundTaskReceiptCard
                receipt={{
                  taskId: "Missing",
                  title: "Missing",
                  status: "queued",
                }}
              />
            )}
          </WorkerPanelProvider>
        </I18nProvider>
      </QueryClientProvider>
    );
  }

  const view = render(<Receipt showMissing={false} />);
  expect(invalidate).not.toHaveBeenCalled();
  view.rerender(<Receipt showMissing />);
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: COORDINATION_TASKS_QUERY_KEY,
  });
  view.rerender(<Receipt showMissing={false} />);
  view.rerender(<Receipt showMissing />);
  expect(invalidate).toHaveBeenCalledOnce();
});

it("polls Worker detail during admission and after the stream closes", async () => {
  rs.useFakeTimers();
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity } },
  });
  const key = [...COORDINATION_TASKS_QUERY_KEY, null, "task", "Review"];
  const admitting = worker("Review", "running");
  admitting.execution!.status = "admitting";
  const running = worker("Review", "running");
  client.setQueryData(key, admitting);
  mocks.getTask.mockResolvedValue(running);
  function Detail({ streamActive }: { streamActive: boolean }) {
    useCoordinationTask("Review", streamActive);
    return null;
  }
  const tree = (streamActive: boolean) => (
    <QueryClientProvider client={client}>
      <Detail streamActive={streamActive} />
    </QueryClientProvider>
  );
  const view = render(tree(true));
  try {
    await act(async () => rs.advanceTimersByTimeAsync(2600));
    expect(mocks.getTask).toHaveBeenCalledOnce();
    await act(async () => rs.advanceTimersByTimeAsync(5100));
    expect(mocks.getTask).toHaveBeenCalledOnce();
    view.rerender(tree(false));
    await act(async () => rs.advanceTimersByTimeAsync(2600));
    expect(mocks.getTask).toHaveBeenCalledTimes(2);
  } finally {
    view.unmount();
    client.clear();
    rs.useRealTimers();
  }
});
