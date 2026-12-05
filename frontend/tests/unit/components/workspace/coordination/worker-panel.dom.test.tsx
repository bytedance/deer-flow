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

import { PromptInputProvider } from "@/components/ai-elements/prompt-input";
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
import { InputBox } from "@/components/workspace/input-box";
import {
  readReferenceEditor,
  referenceToken,
} from "@/components/workspace/mentions/inline-references";
import { MessageList as RealMessageList } from "@/components/workspace/messages/message-list";
import { ArtifactDraftsProvider } from "@/core/artifacts/draft-context";
import {
  COORDINATION_TASKS_QUERY_KEY,
  useCoordinationTask,
  type TaskSummary,
} from "@/core/coordination";
import { I18nProvider } from "@/core/i18n/context";
import type {
  HitlApprovalRequest,
  HumanInputRequest,
  HumanInputResponse,
} from "@/core/messages/human-input";

const mocks = rs.hoisted(() => ({
  fetchWrite: rs.fn<(url: string, init: RequestInit) => Promise<Response>>(),
  cancel: rs.fn(),
  approvalRequests: [] as HitlApprovalRequest[],
  submitHitlApproval: rs.fn(),
  getTask: rs.fn<(id: string) => Promise<TaskSummary>>(
    () => new Promise(() => undefined),
  ),
  liveMessages: [] as Message[],
  streamApproval: false,
  messages: rs.fn<(props: ComponentProps<typeof RealMessageList>) => void>(),
  stream: rs.fn(),
  sidecar: null as { open: boolean; close: () => void } | null,
  permissions: ["runs:create", "runs:cancel"],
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
  useAuth: () => ({ user: { permissions: mocks.permissions } }),
}));
rs.mock("@/core/threads/hooks", () => ({
  threadHistoryQueryKey: (id: string) => ["thread-messages", id],
  useThreadMetadata: () => ({ isLoading: false }),
  useInfiniteThreads: () => ({ isPending: false }),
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
rs.mock("@/core/models/hooks", () => ({
  useModels: () => ({ models: [], isLoading: false, isFetching: false }),
}));
rs.mock("@/core/skills/hooks", () => ({
  useSkills: () => ({ skills: [], isLoading: false, isFetching: false }),
}));
rs.mock("@/core/api/fetcher", () => ({
  fetch: async (url: string, init: RequestInit) => {
    if (url.endsWith("/cancel") && typeof init.body === "string") {
      const revision = (JSON.parse(init.body) as { expected_revision: number })
        .expected_revision;
      return Response.json(
        await mocks.cancel(
          decodeURIComponent(url.split("/").at(-2)!),
          revision,
        ),
      );
    }
    if (init.method) return mocks.fetchWrite(url, init);
    const id = decodeURIComponent(url.slice(url.lastIndexOf("/") + 1));
    return Response.json(await mocks.getTask(id));
  },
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
  rs.unstubAllGlobals();
  mocks.sidecar = null;
  mocks.liveMessages = [];
  mocks.streamApproval = false;
  mocks.approvalRequests = [];
  mocks.permissions = ["runs:create", "runs:cancel"];
  mocks.fetchWrite.mockReset();
  mocks.getTask.mockReset();
  mocks.getTask.mockImplementation(() => new Promise(() => undefined));
});

function openWorker(task: TaskSummary) {
  render(
    <Providers>
      <WorkerPanelProvider tasks={[task]} onOpen={() => undefined}>
        <ThreadWorkersTrigger />
        <WorkerThreadPanel />
      </WorkerPanelProvider>
    </Providers>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Session relations" }));
}

function workerInput() {
  return screen.getByRole<HTMLTextAreaElement>("textbox", {
    name: "Message this worker",
  });
}

function expectComposerHidden() {
  expect(
    screen.queryByRole("textbox", { name: "Message this worker" }),
  ).toBeNull();
}

function continueWorker() {
  return screen.getByRole("button", { name: "Continue this worker" });
}

function sendButton() {
  return screen.getByRole<HTMLButtonElement>("button", { name: "Send" });
}

function requestBody(index: number): Record<string, unknown> {
  const body = mocks.fetchWrite.mock.calls[index]?.[1].body;
  if (typeof body !== "string") throw new Error("Expected a JSON request body");
  return JSON.parse(body) as Record<string, unknown>;
}

const uuidV4 =
  /^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/i;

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
      { ...worker("Expired", "running", true), authorization_required: true },
    ]),
  );
  expect(
    screen.getByRole("button", { name: "Expired · Authorization expired" }),
  ).toBeDefined();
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

it("sends a follow-up on the original worker thread without crypto.randomUUID", async () => {
  rs.stubGlobal("crypto", {
    getRandomValues: crypto.getRandomValues.bind(crypto),
  });
  mocks.fetchWrite.mockResolvedValue(Response.json({ sequence: 2 }));
  const done = worker("Review", "succeeded");
  openWorker(done);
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
  expectComposerHidden();
  fireEvent.click(continueWorker());
  expect(screen.getByText("Sending will reopen this worker")).toBeDefined();
  fireEvent.change(workerInput(), { target: { value: "Revise this" } });
  expect(screen.getByText("Sending will reopen this worker")).toBeDefined();
  fireEvent.click(sendButton());
  await waitFor(() =>
    expect(mocks.fetchWrite).toHaveBeenCalledWith(
      "/api/coordination/tasks/Review/inputs",
      expect.objectContaining({ method: "POST" }),
    ),
  );
  expect(requestBody(0)).toEqual({
    request_id: expect.stringMatching(uuidV4),
    content: "Revise this",
  });
  await waitFor(expectComposerHidden);
});

it.each(["succeeded", "running"] as const)(
  "shows the %s worker's progress and artifacts with a dismissible follow-up",
  (status) => {
    const task = worker("Review", status);
    task.execution!.artifacts = [
      { id: "output", source_path: "/outputs/review.md" },
    ];
    openWorker(task);
    expect(screen.getByText("Worker messages")).toBeDefined();
    expect(screen.getByText("review.md").closest("details")?.open).toBe(true);
    expectComposerHidden();
    fireEvent.click(continueWorker());
    fireEvent.change(workerInput(), {
      target: { value: "Discard this draft" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expectComposerHidden();
    fireEvent.click(continueWorker());
    expect(workerInput().value).toBe("");
  },
);

it("closes the follow-up composer when selecting a different worker", () => {
  function SwitchWorker() {
    const { openTask } = useWorkerPanel();
    return (
      <>
        <button type="button" onClick={() => openTask("Review")}>
          Open Review
        </button>
        <button type="button" onClick={() => openTask("Research")}>
          Open Research
        </button>
      </>
    );
  }
  render(
    <Providers>
      <WorkerPanelProvider
        tasks={[worker("Review", "succeeded"), worker("Research", "running")]}
        onOpen={() => undefined}
      >
        <SwitchWorker />
        <WorkerThreadPanel />
      </WorkerPanelProvider>
    </Providers>,
  );

  fireEvent.click(screen.getByRole("button", { name: "Open Review" }));
  fireEvent.click(continueWorker());
  fireEvent.change(workerInput(), { target: { value: "Revise this" } });
  fireEvent.click(screen.getByRole("button", { name: "Open Research" }));
  expectComposerHidden();
  fireEvent.click(screen.getByRole("button", { name: "Open Review" }));
  expectComposerHidden();
  fireEvent.click(continueWorker());
  expect(workerInput().value).toBe("");
});

it("binds an inline clarification reply to the pause without crypto.randomUUID", async () => {
  rs.stubGlobal("crypto", {
    getRandomValues: crypto.getRandomValues.bind(crypto),
  });
  const task = worker("Review", "running", true);
  Object.assign(task.execution!, {
    pending_input: {
      kind: "clarification",
      request: { request_id: "question:1" },
    },
  });
  mocks.fetchWrite.mockResolvedValue(Response.json(task));
  openWorker(task);
  expect(
    screen.queryByRole("button", { name: "Continue this worker" }),
  ).toBeNull();
  fireEvent.change(workerInput(), { target: { value: "West" } });
  fireEvent.click(sendButton());
  await waitFor(() =>
    expect(mocks.fetchWrite).toHaveBeenCalledWith(
      "/api/coordination/tasks/Review/resume",
      expect.objectContaining({ method: "POST" }),
    ),
  );
  expect(requestBody(0)).toEqual({
    request_id: expect.stringMatching(uuidV4),
    value: "West",
    expected_execution_id: "run",
    expected_interrupt_id: "question:1",
  });
});

it("keeps the same request ID for a retry and changes it when either pause ID changes", async () => {
  const paused = (id: string, interruptId: string) => {
    const task = worker("Review", "running", true);
    Object.assign(task.execution!, {
      id,
      pause_kind: null,
      pending_input: { kind: "interrupt", interrupt_id: interruptId },
    });
    return task;
  };
  const initial = paused("run-1", "pause-1");
  mocks.getTask.mockResolvedValue(initial);
  mocks.fetchWrite
    .mockRejectedValueOnce(new Error("Connection lost"))
    .mockImplementationOnce(async () => {
      mocks.getTask.mockResolvedValue(paused("run-1", "pause-2"));
      throw new Error("Connection lost");
    })
    .mockImplementationOnce(async () => {
      mocks.getTask.mockResolvedValue(paused("run-2", "pause-2"));
      throw new Error("Connection lost");
    })
    .mockResolvedValueOnce(Response.json(initial));
  openWorker(initial);
  fireEvent.change(workerInput(), { target: { value: "West" } });

  for (let count = 1; count <= 4; count += 1) {
    await act(async () => fireEvent.click(sendButton()));
    await waitFor(() => {
      expect(mocks.fetchWrite).toHaveBeenCalledTimes(count);
      expect(mocks.getTask.mock.calls.length).toBeGreaterThanOrEqual(count + 1);
      expect(sendButton().disabled).toBe(false);
    });
  }
  const first = requestBody(0);
  expect(first).toEqual({
    request_id: expect.stringMatching(uuidV4),
    expected_execution_id: "run-1",
    expected_interrupt_id: "pause-1",
    value: "West",
  });
  expect(requestBody(1)).toEqual(first);
  const nextInterrupt = requestBody(2);
  expect(nextInterrupt).toEqual({
    ...first,
    expected_interrupt_id: "pause-2",
    request_id: expect.stringMatching(uuidV4),
  });
  expect(nextInterrupt.request_id).not.toBe(first.request_id);
  expect(requestBody(3)).toEqual({
    ...nextInterrupt,
    expected_execution_id: "run-2",
    request_id: expect.stringMatching(uuidV4),
  });
  expect(requestBody(3).request_id).not.toBe(nextInterrupt.request_id);
});

it("keeps worker input locked until an authorized renewal refreshes the task", async () => {
  const task = worker("Review / west", "running");
  task.authorization_required = true;
  const renewed = { ...task, authorization_required: false };
  let finishRefresh!: (summary: TaskSummary) => void;
  mocks.getTask.mockResolvedValueOnce(task).mockImplementationOnce(
    () =>
      new Promise<TaskSummary>((resolve) => {
        finishRefresh = resolve;
      }),
  );
  let finishRenewal!: () => void;
  mocks.fetchWrite.mockImplementationOnce(
    () =>
      new Promise<Response>((resolve) => {
        finishRenewal = () => resolve(Response.json(renewed));
      }),
  );
  openWorker(task);
  expect(screen.queryByText("Running")).toBeNull();
  expect(screen.getByText("Authorization expired")).toBeDefined();
  expect(screen.getByRole("alert").textContent).toContain(
    "This worker’s authorization has expired.",
  );
  expectComposerHidden();
  expect(
    screen.queryByRole("button", { name: "Continue this worker" }),
  ).toBeNull();
  expect(mocks.messages.mock.lastCall?.[0].onSubmitHumanInput).toBeUndefined();
  expect(mocks.messages.mock.lastCall?.[0].onSubmitApproval).toBeUndefined();
  const renew = screen.getByRole<HTMLButtonElement>("button", {
    name: "Renew authorization",
  });
  fireEvent.click(renew);
  expect(renew.disabled).toBe(true);
  expect(mocks.fetchWrite).toHaveBeenCalledExactlyOnceWith(
    "/api/coordination/tasks/Review%20%2F%20west/authorization",
    expect.objectContaining({ method: "PUT" }),
  );
  await act(async () => finishRenewal());
  await waitFor(() => expect(mocks.getTask).toHaveBeenCalledTimes(2));
  expect(renew.disabled).toBe(true);
  expectComposerHidden();
  expect(
    screen.queryByRole("button", { name: "Continue this worker" }),
  ).toBeNull();
  await act(async () => finishRefresh(renewed));
  await screen.findByText("Running");
  expect(screen.queryByRole("alert")).toBeNull();
  fireEvent.click(continueWorker());
  expect(workerInput().disabled).toBe(false);
  expect(sendButton().disabled).toBe(false);
});

it.each([true, false])(
  "submits a clarification card reply only when its execution is available (%s)",
  async (hasExecution) => {
    const task = worker("Review", "running", true);
    if (!hasExecution) task.execution = null;
    mocks.fetchWrite.mockResolvedValue(Response.json(task));
    openWorker(task);
    const request: HumanInputRequest = {
      version: 1,
      kind: "human_input_request",
      source: "ask_clarification",
      request_id: "card:question-1",
      question: "Which region?",
      input_mode: "free_text",
    };
    const response: HumanInputResponse = {
      version: 1,
      kind: "human_input_response",
      source: request.source,
      request_id: request.request_id,
      response_kind: "text",
      value: "West",
    };
    const submit = mocks.messages.mock.lastCall?.[0].onSubmitHumanInput;
    expect(submit).toBeDefined();
    await act(async () => {
      expect(await submit?.(request, response)).toBe(hasExecution);
    });
    if (hasExecution) {
      expect(requestBody(0)).toEqual({
        request_id: expect.stringMatching(uuidV4),
        value: expect.stringContaining("West"),
        expected_execution_id: "run",
        expected_interrupt_id: "card:question-1",
      });
    } else {
      expect(mocks.fetchWrite).not.toHaveBeenCalled();
    }
  },
);

it("shows the expired grant without offering renewal to a read-only viewer", () => {
  const task = worker("Review", "running", true);
  task.authorization_required = true;
  mocks.permissions = ["runs:read"];
  openWorker(task);
  expect(screen.getByText("Authorization expired")).toBeDefined();
  expect(
    screen.queryByRole("button", { name: "Renew authorization" }),
  ).toBeNull();
  expectComposerHidden();
});

it("keeps input locked and offers a manual retry after renewal fails", async () => {
  const task = { ...worker("Review", "running"), authorization_required: true };
  mocks.getTask.mockResolvedValue(task);
  mocks.fetchWrite.mockResolvedValueOnce(
    Response.json({ detail: "Missing worker permissions" }, { status: 403 }),
  );
  openWorker(task);
  const renew = screen.getByRole<HTMLButtonElement>("button", {
    name: "Renew authorization",
  });
  await act(async () => fireEvent.click(renew));
  await waitFor(() => {
    expect(mocks.getTask).toHaveBeenCalledTimes(2);
    expect(renew.disabled).toBe(false);
  });
  expect(mocks.fetchWrite).toHaveBeenCalledTimes(1);
  expectComposerHidden();
  expect(
    screen.queryByRole("button", { name: "Continue this worker" }),
  ).toBeNull();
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

function MainComposer({ initialValue }: { initialValue?: string }) {
  return (
    <div data-testid="main-composer">
      <PromptInputProvider>
        <InputBox
          threadId="parent"
          initialValue={initialValue}
          status="ready"
          context={{ mode: "flash" } as never}
        />
      </PromptInputProvider>
    </div>
  );
}

it("references from the relation row without opening the panel and inserts only once", () => {
  const task = worker("Review", "succeeded");
  const onOpen = rs.fn();
  render(
    <Providers>
      <WorkerPanelProvider tasks={[task]} onOpen={onOpen}>
        <SessionRelationsCard />
        <MainComposer initialValue="Check this" />
      </WorkerPanelProvider>
    </Providers>,
  );
  const quick = screen.getByRole("button", {
    name: "Reference Review in main chat",
  });
  expect(quick.closest("button button")).toBeNull();
  fireEvent.click(quick);
  fireEvent.click(quick);
  const editor = screen.getByRole("textbox");
  expect(document.activeElement).toBe(editor);
  expect(readReferenceEditor(editor)).toBe(
    `Check this ${referenceToken("worker", "Review", "Review")} `,
  );
  expect(screen.getAllByTestId("worker-reference-chip")).toHaveLength(1);
  expect(onOpen).not.toHaveBeenCalled();
});

it("disables the relation reference shortcut when the chat is a managed worker", () => {
  const task = worker("Review", "succeeded");
  const tree = (allowWorkerReferences: boolean) => (
    <Providers>
      <ChatBox
        threadId="coord-worker-meeting"
        workerTasks={[task]}
        allowWorkerReferences={allowWorkerReferences}
      >
        <MainComposer />
      </ChatBox>
    </Providers>
  );
  const view = render(tree(true));
  expect(
    screen.getByRole("button", { name: "Reference Review in main chat" }),
  ).toBeTruthy();
  view.rerender(tree(false));
  expect(
    screen.queryByRole("button", { name: "Reference Review in main chat" }),
  ).toBeNull();
});

it("references at the last caret while keeping the worker follow-up draft separate", () => {
  const task = worker("Review", "succeeded");
  render(
    <Providers>
      <WorkerPanelProvider tasks={[task]} onOpen={() => undefined}>
        <ThreadWorkersTrigger />
        <Selection />
        <MainComposer />
        <WorkerThreadPanel />
      </WorkerPanelProvider>
    </Providers>,
  );
  const main = screen.getByTestId("main-composer");
  const textarea = main.querySelector("textarea")!;
  textarea.focus();
  fireEvent.change(textarea, {
    target: { value: "See next", selectionStart: 4, selectionEnd: 4 },
  });
  fireEvent.click(screen.getByRole("button", { name: "Session relations" }));
  fireEvent.click(screen.getByRole("button", { name: "Continue this worker" }));
  const workerInput = screen.getByRole<HTMLTextAreaElement>("textbox", {
    name: "Message this worker",
  });
  workerInput.focus();
  fireEvent.change(workerInput, { target: { value: "Worker-only draft" } });
  const reference = screen.getByRole("button", {
    name: "Reference in main chat",
  });
  fireEvent.click(reference);
  fireEvent.click(reference);
  const editor = main.querySelector<HTMLElement>('[role="textbox"]')!;
  expect(readReferenceEditor(editor)).toBe(
    `See ${referenceToken("worker", "Review", "Review")} next`,
  );
  expect(document.activeElement).toBe(editor);
  expect(workerInput.value).toBe("Worker-only draft");
  expect(screen.getByRole("status").textContent).toBe("Review");
});

it.each(["insert", "duplicate", "full"] as const)(
  "closes the mobile worker sheet and restores composer focus after %s",
  async (scenario) => {
    setViewportWidth(500);
    const token = referenceToken("worker", "Review", "Review");
    const existing =
      scenario === "duplicate"
        ? `${token} `
        : scenario === "full"
          ? Array.from({ length: 8 }, (_, i) =>
              referenceToken("worker", `id-${i}`, `Worker ${i}`),
            ).join(" ")
          : "";
    render(
      <Providers>
        <ChatBox
          threadId="parent"
          workerTasks={[worker("Review", "succeeded")]}
        >
          <ThreadWorkersTrigger />
          <MainComposer initialValue={existing} />
        </ChatBox>
      </Providers>,
    );
    const trigger = screen.getByRole("button", { name: "Session relations" });
    trigger.focus();
    fireEvent.click(trigger);
    const reference = await screen.findByRole("button", {
      name: "Reference in main chat",
    });
    const dialog = screen.getByRole("dialog");
    const autoFocus = rs.fn();
    dialog.addEventListener("focusScope.autoFocusOnUnmount", autoFocus);
    fireEvent.click(reference);
    expect(screen.queryByRole("dialog")).toBeNull();
    trigger.focus();
    await waitFor(() => expect(autoFocus).toHaveBeenCalledOnce());
    expect((autoFocus.mock.calls[0]?.[0] as Event).defaultPrevented).toBe(true);
    const editor = screen.getByRole("textbox");
    await waitFor(() => expect(document.activeElement).toBe(editor));
    expect(readReferenceEditor(editor)).toBe(
      scenario === "insert" ? `${token} ` : existing,
    );
  },
);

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
    expectComposerHidden();
    expect(
      screen.queryByRole("button", { name: "Continue this worker" }),
    ).toBeNull();
    expect(
      screen.getByText("Review the tool approval above to continue."),
    ).toBeDefined();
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
    mocks.fetchWrite.mockResolvedValue(Response.json(task));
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
    expectComposerHidden();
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
      expect(mocks.fetchWrite).not.toHaveBeenCalled();
    } else {
      await waitFor(() =>
        expect(mocks.fetchWrite).toHaveBeenCalledExactlyOnceWith(
          "/api/coordination/tasks/Review/resume",
          expect.objectContaining({ method: "POST" }),
        ),
      );
      expect(requestBody(0)).toEqual({
        request_id: expect.stringMatching(uuidV4),
        value: { responses },
        expected_execution_id: "run",
        expected_interrupt_id: "hitl_approval:worker:call-1",
      });
      expect(mocks.submitHitlApproval).not.toHaveBeenCalled();
    }
  },
);

it("opens an inherited worker receipt in a branch without offering a reference", async () => {
  mocks.getTask.mockResolvedValue(worker("Historical", "succeeded"));
  render(
    <Providers>
      <WorkerPanelProvider tasks={[]} onOpen={() => undefined}>
        <MainComposer />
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
  expect(
    screen.queryByRole("button", { name: "Reference in main chat" }),
  ).toBeNull();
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
