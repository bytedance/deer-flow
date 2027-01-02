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
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { toast } from "sonner";

import { PromptInputProvider } from "@/components/ai-elements/prompt-input";
import { TooltipProvider } from "@/components/ui/tooltip";
import ChatPage from "@/components/workspace/chats/chat-page";
import { WorkerPanelProvider } from "@/components/workspace/coordination/context";
import type { InputBoxSubmitOptions } from "@/components/workspace/input-box";
import { referenceToken } from "@/components/workspace/mentions/inline-references";
import { MessageList } from "@/components/workspace/messages/message-list";
import {
  COORDINATION_TASKS_QUERY_KEY,
  type TaskSummary,
} from "@/core/coordination";
import { I18nProvider } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import type { HitlApprovalRequest } from "@/core/messages/human-input";
import type { MessageGroup } from "@/core/messages/utils";
import type { ModelControlDecision } from "@/core/models/control";
import { stageProjectAttachment } from "@/core/projects/composer-attach";
import {
  buildComposerDraftKey,
  readComposerDraft,
  writeComposerDraft,
} from "@/core/threads/composer-draft";

const mocks = rs.hoisted(() => ({
  fetch: rs.fn<(url: string, init: RequestInit) => Promise<Response>>(),
  sendMessage: rs.fn<
    (
      threadId: string,
      message: unknown,
      context: unknown,
      options?: InputBoxSubmitOptions,
    ) => Promise<void>
  >(async () => undefined),
  sendInput: rs.fn(async () => undefined),
  submitHitlApproval: rs.fn(async () => true),
  stop: rs.fn(async () => undefined),
  replace: rs.fn(),
  onStreamOptions:
    rs.fn<
      (options: {
        context: { client?: { capabilities?: Record<string, boolean> } };
        onFinish: (state: { title: string; messages: Message[] }) => void;
      }) => void
    >(),
  metadata: undefined as null | undefined,
  messages: undefined as Message[] | undefined,
  approvalRequests: [] as HitlApprovalRequest[],
  prepareModel: rs.fn<() => Promise<ModelControlDecision | null>>(
    async () => null,
  ),
  streaming: false,
  threadId: "",
  permissions: ["runs:read", "runs:create"],
  search: new URLSearchParams(),
  tasks: [] as TaskSummary[],
}));

rs.mock("next/navigation", () => ({
  useParams: () => ({ thread_id: mocks.threadId }),
  usePathname: () => `/workspace/chats/${mocks.threadId}`,
  useSearchParams: () => mocks.search,
  useRouter: () => ({ replace: mocks.replace }),
}));
rs.mock("@/core/auth/AuthProvider", () => ({
  useAuth: () => ({ user: { id: "owner", permissions: mocks.permissions } }),
}));
rs.mock("@/core/api/fetcher", () => ({
  fetch: async (url: string, init: RequestInit) => {
    if (url.startsWith("/api/coordination/")) return mocks.fetch(url, init);
    if (url === "/api/skills") return Response.json({ skills: [] });
    if (url === "/api/features") {
      return Response.json({
        conversation_references: { enabled: true, max_references: 3 },
      });
    }
    return new Response(null, { status: 404 });
  },
}));
rs.mock("@/core/features", () => ({
  useBrowserControlEnabled: () => ({ enabled: false }),
  useKnowledgeBaseEnabled: () => ({ scopeSelectionEnabled: false }),
}));
rs.mock("@/core/models/hooks", () => ({
  useModels: () => ({ models: [], tokenUsageEnabled: false }),
}));
rs.mock("@/core/models/use-model-control", () => ({
  useModelControl: () => ({ busy: false, prepare: mocks.prepareModel }),
}));
rs.mock("@/core/scheduled-tasks/events", () => ({
  useThreadScheduledTaskEvents: () => ({ data: [] }),
}));
rs.mock("@/core/scheduled-tasks/hooks", () => ({
  useScheduleToolResultRefresh: () => undefined,
}));
rs.mock("@/core/threads/hooks", () => {
  const messages: Message[] = [
    { id: "question", type: "human", content: "Make a plan" },
    { id: "answer", type: "ai", content: "Here is the plan." },
  ];
  return {
    threadHistoryQueryKey: (id: string) => ["thread-messages", id],
    useThreadStream: (options: Parameters<typeof mocks.onStreamOptions>[0]) => {
      mocks.onStreamOptions(options);
      return {
        thread: {
          messages: mocks.messages ?? messages,
          values: {},
          isLoading: mocks.streaming,
          stop: mocks.stop,
          getMessagesMetadata: () => undefined,
        },
        approvalRequests: mocks.approvalRequests,
        submitHitlApproval: mocks.submitHitlApproval,
        hasPendingApproval: mocks.approvalRequests.length > 0,
        isStreamActive: mocks.streaming,
        runInputs: [],
        canSendInput: mocks.streaming,
        sendMessage: mocks.sendMessage,
        sendInput: mocks.sendInput,
      };
    },
    useThreadMetadata: () => ({ data: mocks.metadata }),
    useThreadTokenUsage: () => ({}),
    useBranchThread: () => ({ isPending: false }),
    useInfiniteThreads: () => ({
      data: {
        pages: [
          [
            {
              thread_id: "meeting",
              values: { title: "Meeting notes" },
            },
          ],
        ],
      },
    }),
  };
});
rs.mock("@/components/workspace/flip-display", () => ({
  FlipDisplay: ({ children }: { children: ReactNode }) => children,
}));
rs.mock("@/components/workspace/chats/chat-box", () => ({
  ChatBox: ({
    allowWorkerReferences,
    children,
  }: {
    allowWorkerReferences?: boolean;
    children: ReactNode;
  }) => (
    <WorkerPanelProvider
      tasks={mocks.tasks}
      onOpen={() => undefined}
      allowWorkerReferences={allowWorkerReferences}
    >
      {children}
    </WorkerPanelProvider>
  ),
}));
rs.mock("@/components/workspace/artifacts", () => ({
  ArtifactTrigger: () => null,
  useArtifacts: () => ({ autoOpen: false, autoSelect: false }),
}));
rs.mock("@/components/workspace/coordination/session-relations-card", () => ({
  ThreadWorkersTrigger: () => null,
  workerStatus: (item: TaskSummary) => item.task.status,
  WorkerStatusDot: () => null,
}));
rs.mock("@/components/workspace/sidecar", () => ({
  SidecarProvider: ({ children }: { children: ReactNode }) => children,
  SidecarTrigger: () => null,
  useMaybeSidecar: () => null,
}));
rs.mock("@/components/workspace/workspace-sidebar-trigger", () => ({
  WorkspaceSidebarTrigger: () => null,
}));
rs.mock("@/components/workspace/thread-archive-status", () => ({
  ThreadArchiveStatus: () => null,
}));
rs.mock("@/components/workspace/thread-background-tasks", () => ({
  ThreadBackgroundTasks: () => null,
}));
rs.mock("@/components/workspace/thread-subagent-batches", () => ({
  ThreadSubagentBatches: () => null,
}));
rs.mock("@/components/workspace/thread-scheduled-tasks-button", () => ({
  ThreadScheduledTasksButton: () => null,
}));
rs.mock("@/components/workspace/thread-extension-actions", () => ({
  ThreadExtensionActions: () => null,
}));
rs.mock("@/components/workspace/chats/use-mark-open-thread-read", () => ({
  useMarkOpenThreadRead: () => () => undefined,
}));
rs.mock("@/components/workspace/search-message-window", () => ({
  SearchableMessageList: (props: React.ComponentProps<typeof MessageList>) => (
    <MessageList {...props} />
  ),
}));
rs.mock("@/components/workspace/messages/virtual-message-list", () => ({
  VirtualMessageList: ({
    groups,
    renderGroup,
  }: {
    groups: MessageGroup[];
    renderGroup: (group: MessageGroup, index: number) => ReactNode;
  }) => groups.map(renderGroup),
}));
rs.mock("@/components/workspace/messages/markdown-content", () => ({
  MarkdownContent: () => null,
}));

afterEach(() => {
  cleanup();
  window.sessionStorage.clear();
  mocks.fetch.mockReset();
  mocks.sendMessage.mockClear();
  mocks.sendInput.mockClear();
  mocks.submitHitlApproval.mockClear();
  mocks.stop.mockClear();
  mocks.replace.mockClear();
  mocks.onStreamOptions.mockClear();
  mocks.prepareModel.mockClear();
  mocks.metadata = undefined;
  mocks.messages = undefined;
  mocks.approvalRequests = [];
  mocks.streaming = false;
  mocks.permissions = ["runs:read", "runs:create"];
  mocks.tasks = [];
});

function showChat(
  threadId: string,
  client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  }),
) {
  mocks.threadId = threadId;
  const page = () => (
    <QueryClientProvider client={client}>
      <I18nProvider initialLocale="en-US">
        <TooltipProvider>
          <PromptInputProvider>
            <ChatPage />
          </PromptInputProvider>
        </TooltipProvider>
      </I18nProvider>
    </QueryClientProvider>
  );
  const view = render(page());
  return {
    ...view,
    switchThread(id: string) {
      mocks.threadId = id;
      view.rerender(page());
    },
  };
}

function task(
  threadId: string,
  authorizationRequired = false,
  status: TaskSummary["task"]["status"] = authorizationRequired
    ? "running"
    : "succeeded",
): TaskSummary {
  return {
    task: {
      id: "review",
      parent_thread_id: "parent",
      parent_run_id: "parent-run",
      title: "Review",
      objective: "Review the plan",
      status,
      revision: 1,
      updated_at: "2026-12-04T00:00:00Z",
    },
    assignment: { thread_id: threadId, assistant_id: "lead_agent" },
    execution: null,
    waiting_for_input: false,
    authorization_required: authorizationRequired,
  };
}

function clarificationMessages(
  id: string,
  question = "Which region?",
): Message[] {
  return [
    {
      id: `ask-${id}`,
      type: "ai",
      content: "",
      tool_calls: [
        { id: `clarify-${id}`, name: "ask_clarification", args: {} },
      ],
    },
    {
      id,
      type: "tool",
      name: "ask_clarification",
      tool_call_id: `clarify-${id}`,
      content: question,
      artifact: {
        human_input: {
          version: 1,
          kind: "human_input_request",
          source: "ask_clarification",
          request_id: id,
          question,
          input_mode: "free_text",
        },
      },
    } as Message,
  ];
}

function pausedTask(
  threadId: string,
  id: string,
  kind: "clarification" | "interrupt" = "clarification",
): TaskSummary {
  return {
    ...task(threadId, false, "running"),
    waiting_for_input: true,
    execution: {
      id: "execution",
      status:
        kind === "clarification"
          ? "waiting_for_clarification"
          : "waiting_for_input",
      run_id: "run",
      pause_kind: kind === "clarification" ? kind : null,
      pending_input:
        kind === "clarification"
          ? { kind, request: { request_id: id } }
          : { kind, interrupt_id: id, prompt: "Which city?" },
    },
  };
}

function replyInput() {
  return screen.getByRole<HTMLTextAreaElement>("textbox", {
    name: enUS.coordinationTasks.replyToWorker,
  });
}

function replyButton() {
  return screen.getByRole<HTMLButtonElement>("button", {
    name: enUS.coordinationTasks.replyToWorker,
  });
}

function expectReplayHidden() {
  expect(
    screen.queryByRole("button", { name: enUS.common.editAndRerun }),
  ).toBeNull();
  expect(
    screen.queryByRole("button", { name: enUS.common.regenerate }),
  ).toBeNull();
  expect(screen.queryByTestId("message-edit-locked")).toBeNull();
}

function composer() {
  return screen.getByPlaceholderText<HTMLTextAreaElement>(
    enUS.inputBox.placeholder,
  );
}

function send() {
  return screen.getByRole<HTMLButtonElement>("button", {
    name: enUS.inputBox.send,
  });
}

function workerThreadQueryKeys(threadId: string) {
  return [
    COORDINATION_TASKS_QUERY_KEY,
    ["thread", threadId],
    ["thread", "metadata", threadId],
    ["thread-messages", threadId],
  ];
}

function mockWorkerInputs(item: TaskSummary) {
  type WorkerInput = { request_id: string; content: string };
  const submit = rs.fn<(body: WorkerInput) => Promise<Response>>(async () =>
    Response.json({ sequence: 1 }),
  );
  mocks.fetch.mockImplementation(async (url, init) => {
    if (
      url === `/api/coordination/tasks/${item.task.id}/inputs` &&
      init.method === "POST"
    ) {
      const submitted = item.task;
      const response = await submit(
        JSON.parse(init.body as string) as WorkerInput,
      );
      if (response.ok) submitted.latest_input_seq = 1;
      return response;
    }
    if (url.includes("/inputs?")) return Response.json([]);
    return Response.json(item);
  });
  return submit;
}

function workerDraft(threadId: string) {
  return readComposerDraft(
    window.sessionStorage,
    buildComposerDraftKey({ userId: "owner", threadId }),
  );
}

function pendingReceipt() {
  let accept!: () => void;
  const promise = new Promise<Response>((resolve) => {
    accept = () => resolve(Response.json({ sequence: 1 }));
  });
  return { promise, accept };
}

function tryFileInputs(container: HTMLElement, input: HTMLTextAreaElement) {
  const file = new File(["notes"], "notes.txt", { type: "text/plain" });
  fireEvent.drop(input, { dataTransfer: { types: ["Files"], files: [file] } });
  fireEvent.paste(input, {
    clipboardData: { items: [{ kind: "file", getAsFile: () => file }] },
  });
  const picker = container.querySelector('input[type="file"]');
  if (picker) fireEvent.change(picker, { target: { files: [file] } });
  expect(
    screen.queryByRole("button", {
      name: enUS.uploads.removeAttachment(file.name),
    }),
  ).toBeNull();
}

it.each([
  "running",
  "ordinary",
  "expired",
  "cancelled",
  "cancelling",
  "forbidden",
] as const)(
  "keeps the draft and blocks sends until the worker lookup resolves (%s)",
  async (outcome) => {
    const threadId = "coord-worker-review";
    let finish!: (response: Response) => void;
    mocks.fetch.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const submit = mockWorkerInputs(task(threadId, false, "running"));
    const client = new QueryClient();
    showChat(threadId, client);
    const input = await screen.findByPlaceholderText<HTMLTextAreaElement>(
      enUS.inputBox.placeholder,
    );
    expect(input.disabled).toBe(false);
    fireEvent.change(input, { target: { value: "Check the appendix" } });
    const blocked = () => {
      expect(
        screen.getByRole<HTMLButtonElement>("button", {
          name: enUS.inputBox.startTurnUnavailable,
        }).disabled,
      ).toBe(true);
      expect(composer().value).toBe("Check the appendix");
      expect(mocks.sendMessage).not.toHaveBeenCalled();
      expect(submit).not.toHaveBeenCalled();
    };
    await act(async () => fireEvent.submit(input.form!));
    blocked();
    await act(async () =>
      finish(
        outcome === "ordinary" || outcome === "forbidden"
          ? new Response(null, { status: outcome === "ordinary" ? 404 : 403 })
          : Response.json(
              task(
                threadId,
                outcome === "expired",
                outcome === "cancelled" || outcome === "cancelling"
                  ? outcome
                  : "running",
              ),
            ),
      ),
    );
    await waitFor(() => expect(client.isFetching()).toBe(0));
    if (outcome === "running" || outcome === "ordinary") {
      await waitFor(() => expect(send().disabled).toBe(false));
      expect(composer().value).toBe("Check the appendix");
      await act(async () => fireEvent.click(send()));
      if (outcome === "running") {
        expect(submit).toHaveBeenCalledExactlyOnceWith({
          request_id: expect.any(String),
          content: "Check the appendix",
        });
        expect(mocks.sendMessage).not.toHaveBeenCalled();
      } else {
        expect(submit).not.toHaveBeenCalled();
        expect(mocks.sendMessage).toHaveBeenCalledOnce();
        expect(mocks.sendMessage.mock.lastCall?.[1]).toEqual({
          text: "Check the appendix",
          files: [],
        });
      }
    } else {
      if (outcome === "expired") await screen.findByRole("alert");
      if (outcome === "cancelled" || outcome === "cancelling")
        await screen.findByRole("link", {
          name: "Back to parent conversation",
        });
      await act(async () => fireEvent.submit(composer().form!));
      blocked();
    }
    expect(
      mocks.fetch.mock.calls.some(([url]) => url.endsWith("/resume")),
    ).toBe(false);
  },
);

it("blocks worker input without permission to resolve the task", async () => {
  mocks.permissions = ["runs:create"];
  showChat("coord-worker-review");
  const input = await screen.findByPlaceholderText<HTMLTextAreaElement>(
    enUS.inputBox.placeholder,
  );
  fireEvent.change(input, { target: { value: "Draft" } });
  await act(async () => fireEvent.submit(input.form!));
  expect(input.value).toBe("Draft");
  expect(mocks.fetch).not.toHaveBeenCalled();
  expect(mocks.sendMessage).not.toHaveBeenCalled();
});

it("hides replay actions while looking up a worker and after confirming a managed thread", async () => {
  mocks.permissions.push("threads:write");
  const threadId = "coord-worker-review";
  mocks.fetch.mockResolvedValueOnce(Response.json(task(threadId)));
  showChat(threadId);
  expectReplayHidden();
  await screen.findByRole("link", { name: "Back to parent conversation" });
  expectReplayHidden();
  expect(
    mocks.onStreamOptions.mock.lastCall?.[0].context.client?.capabilities
      ?.clarification_uploads,
  ).not.toBe(true);
  expect(send().disabled).toBe(false);
});

it.each([false, true])(
  "advertises clarification uploads only with thread write access (%s)",
  (writable) => {
    if (writable) mocks.permissions.push("threads:write");
    showChat("orders");
    const context = mocks.onStreamOptions.mock.lastCall?.[0].context;
    expect(context?.client?.capabilities?.clarification_uploads === true).toBe(
      writable,
    );
  },
);

it("binds only the selected worker when a model prefix precedes two identical labels", async () => {
  const threadId = "parent-with-model";
  const prefix = "这次用 ds：";
  const worker = referenceToken("worker", "a", "日报");
  writeComposerDraft(
    window.sessionStorage,
    buildComposerDraftKey({ userId: "owner", threadId }),
    {
      text: `${prefix}  🚀 取消 ${worker} 并保留 @日报`,
      skillName: null,
    },
  );
  mocks.prepareModel.mockResolvedValueOnce({
    status: "resolved",
    scope: "turn",
    model_name: "ds",
    query: "ds",
    candidates: [],
    task_offset: prefix.length,
  });
  showChat(threadId);
  await screen.findByTestId("worker-reference-chip");
  fireEvent.click(send());
  await waitFor(() => expect(mocks.sendMessage).toHaveBeenCalledOnce());
  expect(mocks.sendMessage.mock.lastCall?.[1]).toEqual({
    text: "🚀 取消 @日报 并保留 @日报",
    files: [],
  });
  expect(
    mocks.sendMessage.mock.lastCall?.[3]?.additionalKwargs?.worker_references,
  ).toEqual([
    { task_id: "a", title: "日报", mention_spans: [{ start: 6, end: 9 }] },
  ]);
});

it("sends literal text from the settled worker composer without attachments or references", async () => {
  const threadId = "coord-worker-review";
  const submit = mockWorkerInputs(task(threadId));
  const { container } = showChat(threadId);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  const input = composer();
  expect(
    screen.queryByRole("button", { name: enUS.inputBox.addAttachments }),
  ).toBeNull();
  expect(
    screen.queryByRole("button", { name: enUS.inputBox.mentionPicker }),
  ).toBeNull();
  tryFileInputs(container, input);
  fireEvent.focus(input);
  fireEvent.change(input, { target: { value: "@meeting", selectionStart: 8 } });
  expect(screen.queryByRole("listbox")).toBeNull();
  fireEvent.change(input, {
    target: { value: "/goal Review @meeting", selectionStart: 21 },
  });
  expect(screen.queryByRole("listbox")).toBeNull();
  expect(screen.getByText("Sending will reopen this worker")).toBeDefined();
  await act(async () => fireEvent.click(send()));
  expect(submit).toHaveBeenCalledExactlyOnceWith({
    request_id: expect.any(String),
    content: "/goal Review @meeting",
  });
  expect(mocks.sendMessage).not.toHaveBeenCalled();
  expect(mocks.prepareModel).not.toHaveBeenCalled();
});

it("keeps a saved draft available when its references and project files block a worker send", async () => {
  const threadId = "coord-worker-draft";
  const submit = mockWorkerInputs(task(threadId));
  writeComposerDraft(
    window.sessionStorage,
    buildComposerDraftKey({ userId: "owner", threadId }),
    {
      text: "Consider this",
      skillName: null,
      conversationReferences: [{ threadId: "meeting", title: "Meeting notes" }],
    },
  );
  stageProjectAttachment(threadId, {
    filename: "notes.txt",
    size_bytes: 5,
    virtual_path: "/mnt/user-data/uploads/notes.txt",
    artifact_url: "/notes.txt",
  });
  showChat(threadId);
  await screen.findByTestId("conversation-reference-chip");
  const editor = screen.getByRole("textbox", {
    name: enUS.inputBox.placeholder,
  });

  editor.textContent = "Consider this";
  fireEvent.input(editor);
  await act(async () => fireEvent.click(send()));
  expect(mocks.sendMessage).not.toHaveBeenCalled();
  expect(submit).not.toHaveBeenCalled();
  expect(editor.textContent).toBe("Consider this");

  fireEvent.click(
    screen.getByRole("button", { name: enUS.inputBox.removeProjectAttachment }),
  );
  await act(async () => fireEvent.click(send()));
  expect(submit).toHaveBeenCalledExactlyOnceWith({
    request_id: expect.any(String),
    content: "Consider this",
  });
  expect(mocks.sendMessage).not.toHaveBeenCalled();
});

it("queues only text from the active managed worker composer", async () => {
  const threadId = "coord-worker-review";
  mocks.streaming = true;
  const submit = mockWorkerInputs(task(threadId, false, "running"));
  const { container } = showChat(threadId);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  expect(
    screen.queryByRole("button", { name: enUS.inputBox.runInputMode }),
  ).toBeNull();
  expect(
    screen.queryByRole("button", { name: enUS.inputBox.addAttachments }),
  ).toBeNull();
  const input = composer();
  tryFileInputs(container, input);
  const queue = screen.getByRole<HTMLButtonElement>("button", {
    name: enUS.inputBox.queueMode,
  });
  expect(queue.disabled).toBe(true);
  fireEvent.change(input, { target: { value: "Include 2025" } });
  fireEvent.click(queue);
  await waitFor(() =>
    expect(submit).toHaveBeenCalledExactlyOnceWith({
      content: "Include 2025",
      request_id: expect.any(String),
    }),
  );
  await waitFor(() => expect(input.value).toBe(""));
  expect(mocks.sendMessage).not.toHaveBeenCalled();
  expect(mocks.sendInput).not.toHaveBeenCalled();
});

it("restores attachments, mentions, and Steer and Queue after a worker lookup returns 404", async () => {
  const threadId = "coord-worker-meeting";
  mocks.streaming = true;
  mocks.fetch.mockResolvedValueOnce(
    Response.json({ detail: "Task not found" }, { status: 404 }),
  );
  showChat(threadId);
  expect(
    await screen.findByRole("button", { name: enUS.inputBox.addAttachments }),
  ).toBeDefined();
  fireEvent.click(
    screen.getByRole("button", { name: enUS.inputBox.mentionPicker }),
  );
  expect(
    await screen.findByRole("listbox", { name: enUS.inputBox.mentionPicker }),
  ).toBeDefined();
  expect(
    await screen.findByRole("option", { name: "Meeting notes" }),
  ).toBeDefined();
  const mode = screen.getByRole("button", { name: enUS.inputBox.runInputMode });
  fireEvent.keyDown(mode, { key: "Enter" });
  expect(await screen.findByRole("menuitem", { name: /^Queue/ })).toBeDefined();
  const steer = screen.getByRole("menuitem", { name: /^Steer/ });
  fireEvent.click(steer);
  fireEvent.change(composer(), { target: { value: "Change course" } });
  fireEvent.click(
    screen.getByRole("button", { name: enUS.inputBox.runInputSend }),
  );
  await waitFor(() =>
    expect(mocks.sendInput).toHaveBeenCalledExactlyOnceWith(
      "Change course",
      "steer",
      [],
    ),
  );
});

it("restores ordinary replay actions and worker mentions after a worker-prefixed thread returns 404", async () => {
  const threadId = "coord-worker-meeting";
  const childWorker = task("coord-worker-child");
  childWorker.task.parent_thread_id = threadId;
  mocks.tasks = [childWorker];
  mocks.fetch.mockResolvedValueOnce(
    Response.json({ detail: "Task not found" }, { status: 404 }),
  );
  showChat(threadId);
  expectReplayHidden();
  for (const name of [enUS.common.editAndRerun, enUS.common.regenerate]) {
    const action = await screen.findByRole<HTMLButtonElement>("button", {
      name,
    });
    expect(action.disabled).toBe(false);
  }
  fireEvent.click(
    await screen.findByRole("button", { name: enUS.inputBox.mentionPicker }),
  );
  expect(await screen.findByRole("option", { name: /Review/ })).toBeDefined();
  expect(mocks.fetch).toHaveBeenCalledWith(
    `/api/coordination/tasks/by-thread/${threadId}`,
    expect.anything(),
  );
});

it("renews authorization in the expanded worker chat and re-enables follow-up", async () => {
  const threadId = "coord-worker-review";
  mocks.fetch
    .mockResolvedValueOnce(Response.json(task(threadId, true)))
    .mockResolvedValueOnce(Response.json(task(threadId)))
    .mockResolvedValueOnce(Response.json(task(threadId)));
  showChat(threadId);
  expect((await screen.findByRole("alert")).textContent).toContain(
    "This worker’s authorization has expired.",
  );
  expect(composer().disabled).toBe(true);
  expect(
    screen.getByRole<HTMLButtonElement>("button", {
      name: enUS.inputBox.startTurnUnavailable,
    }).disabled,
  ).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Renew authorization" }));
  await waitFor(() => {
    expect(composer().disabled).toBe(false);
    expect(send().disabled).toBe(false);
  });
  expect(
    mocks.fetch.mock.calls.map(([url, init]) => [url, init.method ?? "GET"]),
  ).toEqual([
    [`/api/coordination/tasks/by-thread/${threadId}`, "GET"],
    ["/api/coordination/tasks/review/authorization", "PUT"],
    [`/api/coordination/tasks/by-thread/${threadId}`, "GET"],
  ]);
  expect(screen.queryByRole("alert")).toBeNull();
  expectReplayHidden();
});

it("keeps renewal unavailable when the expanded worker is read-only", async () => {
  const threadId = "coord-worker-review";
  mocks.permissions = ["runs:read"];
  mocks.fetch.mockResolvedValueOnce(Response.json(task(threadId, true)));
  showChat(threadId);
  await screen.findByRole("alert");
  expect(
    screen.queryByRole("button", { name: "Renew authorization" }),
  ).toBeNull();
  expect(composer().disabled).toBe(true);
});

it.each(["queued", "admitting", "admission_failed"] as const)(
  "keeps an expanded %s worker without thread metadata open",
  async (status) => {
    const threadId = "coord-worker-review";
    const item = task(
      threadId,
      false,
      status === "queued"
        ? "queued"
        : status === "admitting"
          ? "running"
          : "failed",
    );
    if (status !== "queued") {
      item.execution = {
        id: "execution",
        status,
        run_id: null,
        pause_kind: null,
      };
    }
    mocks.metadata = null;
    mocks.messages = [];
    mocks.fetch.mockResolvedValueOnce(Response.json(item));
    showChat(threadId);
    await screen.findByRole("link", { name: "Back to parent conversation" });
    expect(mocks.replace).not.toHaveBeenCalled();
  },
);

it("redirects a worker-prefixed URL with no task or thread", async () => {
  mocks.metadata = null;
  mocks.messages = [];
  mocks.fetch.mockResolvedValueOnce(new Response(null, { status: 404 }));
  showChat("coord-worker-missing");
  expect(mocks.replace).not.toHaveBeenCalled();
  await waitFor(() =>
    expect(mocks.replace).toHaveBeenCalledWith("/workspace/chats/new"),
  );
});

it.each([true, false])(
  "stops an expanded worker through task cancellation (task already loaded: %s)",
  async (loaded) => {
    const threadId = "coord-worker-review";
    const item = task(threadId, false, "running");
    item.task.revision = 7;
    const client = new QueryClient();
    const invalidate = rs.spyOn(client, "invalidateQueries");
    mocks.permissions.push("runs:cancel");
    mocks.streaming = true;
    if (!loaded) {
      mocks.fetch.mockImplementationOnce(() => new Promise(() => undefined));
    }
    mocks.fetch.mockImplementation(async (url) =>
      Response.json(url.endsWith("/cancel") ? item.task : item),
    );
    showChat(threadId, client);
    if (loaded) {
      await screen.findByRole("link", { name: "Back to parent conversation" });
    }
    fireEvent.click(
      screen.getByRole("button", { name: enUS.inputBox.stopRun }),
    );
    await waitFor(() => {
      expect(mocks.fetch).toHaveBeenCalledWith(
        "/api/coordination/tasks/review/cancel",
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({ expected_revision: 7 }),
        }),
      );
      for (const queryKey of workerThreadQueryKeys(threadId)) {
        expect(invalidate).toHaveBeenCalledWith({ queryKey });
      }
    });
    expect(mocks.stop).not.toHaveBeenCalled();
    if (!loaded) {
      expect(mocks.fetch.mock.calls.slice(0, 3).map(([url]) => url)).toEqual([
        `/api/coordination/tasks/by-thread/${threadId}`,
        `/api/coordination/tasks/by-thread/${threadId}`,
        "/api/coordination/tasks/review/cancel",
      ]);
    }
  },
);

it("reports a failed task cancellation and still refreshes the worker", async () => {
  const threadId = "coord-worker-review";
  const client = new QueryClient();
  const invalidate = rs.spyOn(client, "invalidateQueries");
  const toastError = rs.spyOn(toast, "error");
  mocks.permissions.push("runs:cancel");
  mocks.streaming = true;
  mocks.fetch.mockImplementation(async (url) =>
    url.endsWith("/cancel")
      ? new Response(null, { status: 409 })
      : Response.json(task(threadId, false, "running")),
  );
  showChat(threadId, client);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  fireEvent.click(screen.getByRole("button", { name: enUS.inputBox.stopRun }));
  await waitFor(() => {
    expect(toastError).toHaveBeenCalledWith(
      enUS.coordinationTasks.actionFailed,
    );
    for (const queryKey of workerThreadQueryKeys(threadId)) {
      expect(invalidate).toHaveBeenCalledWith({ queryKey });
    }
  });
  expect(mocks.stop).not.toHaveBeenCalled();
  toastError.mockRestore();
});

it("shows the worker execution error above the composer", async () => {
  const threadId = "coord-worker-review";
  const item = task(threadId, false, "failed");
  item.execution = {
    id: "execution",
    status: "admission_failed",
    run_id: null,
    pause_kind: null,
    error: "Worker could not be admitted",
  };
  mocks.fetch.mockResolvedValueOnce(Response.json(item));
  showChat(threadId);
  const error = await screen.findByRole("alert");
  expect(error.textContent).toBe("Worker could not be admitted");
  expect(
    error.compareDocumentPosition(composer()) &
      Node.DOCUMENT_POSITION_FOLLOWING,
  ).toBeTruthy();
});

it("keeps follow-ups and each pause's draft and retry ID separate", async () => {
  const threadId = "coord-worker-review";
  const running = task(threadId, false, "running");
  const first = pausedTask(threadId, "question-1");
  const second = pausedTask(threadId, "question-2");
  let current = running;
  const client = new QueryClient();
  const resume = rs
    .fn<(init: RequestInit) => Promise<Response>>()
    .mockRejectedValueOnce(new Error("Connection lost"))
    .mockRejectedValueOnce(new Error("Connection lost"))
    .mockImplementation(async () => Response.json(running));
  mocks.fetch.mockImplementation(async (url, init) =>
    url.endsWith("/resume") ? resume(init) : Response.json(current),
  );
  async function refresh(item: TaskSummary) {
    current = item;
    await act(async () => {
      await client.refetchQueries({ queryKey: COORDINATION_TASKS_QUERY_KEY });
    });
  }
  showChat(threadId, client);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  const followUp = "Check the appendix next";
  fireEvent.change(composer(), { target: { value: followUp } });
  await refresh(first);
  await waitFor(() => expect(replyInput().value).toBe(""));
  expect(replyButton().disabled).toBe(true);
  fireEvent.click(replyButton());
  expect(resume).not.toHaveBeenCalled();
  expect(
    readComposerDraft(
      window.sessionStorage,
      buildComposerDraftKey({ userId: "owner", threadId }),
    )?.text,
  ).toBe(followUp);

  fireEvent.change(replyInput(), { target: { value: "West" } });
  await act(async () => fireEvent.click(replyButton()));
  await waitFor(() => expect(resume).toHaveBeenCalledOnce());
  await refresh(second);
  await waitFor(() => expect(replyInput().value).toBe(""));
  fireEvent.change(replyInput(), { target: { value: "East" } });
  await act(async () => fireEvent.click(replyButton()));
  await waitFor(() => expect(resume).toHaveBeenCalledTimes(2));

  await refresh(first);
  await waitFor(() => expect(replyInput().value).toBe("West"));
  current = running;
  fireEvent.click(replyButton());
  await waitFor(() => expect(composer().value).toBe(followUp));
  await refresh(first);
  await waitFor(() => expect(replyInput().value).toBe(""));
  await refresh(second);
  await waitFor(() => expect(replyInput().value).toBe("East"));
  fireEvent.click(replyButton());
  await waitFor(() => expect(replyInput().value).toBe(""));
  const bodies = resume.mock.calls.map(
    ([init]) => JSON.parse(init.body as string) as Record<string, unknown>,
  );
  expect(bodies[0]).toEqual({
    request_id: expect.any(String),
    expected_execution_id: "execution",
    expected_interrupt_id: "question-1",
    value: "West",
  });
  expect(bodies[1]).toMatchObject({
    expected_interrupt_id: "question-2",
    value: "East",
  });
  expect(bodies[1]?.request_id).not.toBe(bodies[0]?.request_id);
  expect(bodies.slice(2)).toEqual(bodies.slice(0, 2));
  expect(mocks.sendMessage).not.toHaveBeenCalled();
});

it.each(["waiting_for_input", "waiting_for_clarification"])(
  "resumes only the matching clarification card with a stable request ID (%s)",
  async (status) => {
    const threadId = "coord-worker-review";
    const item = pausedTask(threadId, "req-active");
    item.execution!.status = status;
    mocks.messages = [
      ...clarificationMessages("req-active"),
      ...clarificationMessages("req-old", "Which year?"),
    ];
    const client = new QueryClient();
    const invalidate = rs.spyOn(client, "invalidateQueries");
    const toastError = rs.spyOn(toast, "error");
    const resume = rs
      .fn<(init: RequestInit) => Promise<Response>>()
      .mockRejectedValueOnce(new Error("Connection lost"))
      .mockResolvedValueOnce(Response.json(item));
    mocks.fetch.mockImplementation(async (url, init) =>
      url.endsWith("/resume") ? resume(init) : Response.json(item),
    );
    showChat(threadId, client);
    await screen.findByRole("link", { name: "Back to parent conversation" });
    const [active, stale] = screen.getAllByTestId("human-input-card");
    const submit = (card: HTMLElement) =>
      within(card).getByRole<HTMLButtonElement>("button", {
        name: enUS.humanInput.submit,
      });
    expect(submit(stale!).disabled).toBe(true);
    fireEvent.click(submit(stale!));
    expect(resume).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("button", {
        name: enUS.coordinationTasks.replyToWorker,
      }),
    ).toBeNull();
    expect(submit(active!).disabled).toBe(false);
    const input = within(active!).getByRole<HTMLTextAreaElement>("textbox");
    fireEvent.change(input, { target: { value: "West" } });
    fireEvent.click(submit(active!));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        enUS.coordinationTasks.actionFailed,
      ),
    );
    expect(input.value).toBe("West");
    for (const queryKey of workerThreadQueryKeys(threadId))
      expect(invalidate).toHaveBeenCalledWith({ queryKey });
    invalidate.mockClear();
    fireEvent.click(submit(active!));
    await waitFor(() => expect(input.value).toBe(""));
    expect(resume).toHaveBeenCalledTimes(2);
    expect(JSON.parse(resume.mock.calls[0]![0].body as string)).toEqual({
      request_id: expect.any(String),
      expected_execution_id: "execution",
      expected_interrupt_id: "req-active",
      value: 'For your clarification "Which region?", my answer is: West',
    });
    expect(resume.mock.calls[1]![0].body).toBe(resume.mock.calls[0]![0].body);
    expect(mocks.sendMessage).not.toHaveBeenCalled();
    for (const queryKey of workerThreadQueryKeys(threadId))
      expect(invalidate).toHaveBeenCalledWith({ queryKey });
    toastError.mockRestore();
  },
);

it("allows a clarification through the ordinary composer transport only after a 404", async () => {
  const threadId = "coord-worker-ordinary";
  mocks.messages = clarificationMessages("question");
  let finish!: (response: Response) => void;
  mocks.fetch.mockReturnValueOnce(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  showChat(threadId);
  const input = within(
    screen.getByTestId("human-input-card"),
  ).getByRole<HTMLTextAreaElement>("textbox");
  expect(input.disabled).toBe(true);
  await act(async () => finish(new Response(null, { status: 404 })));
  await waitFor(() => expect(input.disabled).toBe(false));
  fireEvent.change(input, { target: { value: "East" } });
  fireEvent.click(screen.getByRole("button", { name: enUS.humanInput.submit }));
  await waitFor(() => expect(mocks.sendMessage).toHaveBeenCalledOnce());
  expect(mocks.sendMessage.mock.lastCall?.[3]?.additionalKwargs).toMatchObject({
    hide_from_ui: true,
    human_input_response: { request_id: "question", value: "East" },
  });
});

it.each(["clarification", "interrupt"] as const)(
  "leaves a stale card read-only alongside the active %s reply",
  async (kind) => {
    const threadId = "coord-worker-review";
    mocks.messages = clarificationMessages("req-old");
    mocks.fetch.mockResolvedValueOnce(
      Response.json(pausedTask(threadId, "req-new", kind)),
    );
    showChat(threadId);
    await screen.findByRole("link", { name: "Back to parent conversation" });
    const stale = within(screen.getByTestId("human-input-card"));
    expect(stale.getByRole<HTMLTextAreaElement>("textbox").disabled).toBe(true);
    expect(replyInput().value).toBe("");
    expect(mocks.sendMessage).not.toHaveBeenCalled();
  },
);

it.each(["interrupt", "clarification"] as const)(
  "resumes an expanded worker %s with a stable retry request ID",
  async (kind) => {
    const threadId = "coord-worker-review";
    const item = pausedTask(threadId, "interrupt", kind);
    item.execution!.status = "waiting_for_input";
    if (kind === "interrupt") {
      Object.assign(item.execution!.pending_input!, {
        prompt: "  ",
        raw_value: { choices: ["West"] },
      });
    }
    const client = new QueryClient();
    const invalidate = rs.spyOn(client, "invalidateQueries");
    const resume = rs
      .fn<(init: RequestInit) => Promise<Response>>()
      .mockRejectedValueOnce(new Error("Connection lost"))
      .mockResolvedValueOnce(Response.json(item));
    mocks.fetch.mockImplementation(async (url, init) =>
      url.endsWith("/resume") ? resume(init) : Response.json(item),
    );
    showChat(threadId, client);
    await screen.findByRole("link", { name: "Back to parent conversation" });
    if (kind === "interrupt") {
      expect(screen.getByText(/"choices":/).textContent).toContain('"West"');
    }

    const value = "West";
    fireEvent.change(replyInput(), { target: { value } });
    await act(async () => fireEvent.click(replyButton()));
    await waitFor(() => expect(resume).toHaveBeenCalledOnce());
    expect(replyInput().value).toBe(value);
    for (const queryKey of workerThreadQueryKeys(threadId)) {
      expect(invalidate).toHaveBeenCalledWith({ queryKey });
    }
    invalidate.mockClear();
    fireEvent.click(replyButton());
    await waitFor(() => expect(replyInput().value).toBe(""));
    expect(resume).toHaveBeenCalledTimes(2);
    const [first] = resume.mock.calls[0]!;
    const [second] = resume.mock.calls[1]!;
    expect(JSON.parse(first.body as string)).toEqual({
      request_id: expect.any(String),
      expected_execution_id: "execution",
      expected_interrupt_id: "interrupt",
      value,
    });
    expect(second.body).toBe(first.body);
    expect(mocks.sendMessage).not.toHaveBeenCalled();
    for (const queryKey of workerThreadQueryKeys(threadId)) {
      expect(invalidate).toHaveBeenCalledWith({ queryKey });
    }
  },
);

it("keeps a failed worker follow-up and its request ID until the retry is acknowledged", async () => {
  const threadId = "coord-worker-review";
  const client = new QueryClient();
  const invalidate = rs.spyOn(client, "invalidateQueries");
  const toastError = rs.spyOn(toast, "error");
  const receipt = pendingReceipt();
  const submit = mockWorkerInputs(task(threadId, false, "failed"))
    .mockRejectedValueOnce(new Error("Connection lost"))
    .mockReturnValueOnce(receipt.promise);
  showChat(threadId, client);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  const content = "Check the numbers";
  fireEvent.change(composer(), { target: { value: content } });
  const expectDraft = () => {
    expect(composer().value).toBe(content);
    expect(workerDraft(threadId)?.text).toBe(content);
  };
  await waitFor(expectDraft);
  await act(async () => fireEvent.click(send()));
  expectDraft();
  expect(toastError).toHaveBeenCalledWith(enUS.coordinationTasks.actionFailed);
  toastError.mockRestore();
  expect(submit).toHaveBeenCalledExactlyOnceWith({
    request_id: expect.any(String),
    content,
  });
  for (const queryKey of workerThreadQueryKeys(threadId))
    expect(invalidate).toHaveBeenCalledWith({ queryKey });
  invalidate.mockClear();

  await act(async () => fireEvent.click(send()));
  expectDraft();
  expect(send().disabled).toBe(true);
  expect(submit.mock.calls[1]).toEqual(submit.mock.calls[0]);
  await act(async () => fireEvent.submit(composer().form!));
  expect(submit).toHaveBeenCalledTimes(2);
  await act(async () => receipt.accept());
  expect(composer().value).toBe("");
  expect(workerDraft(threadId)).toBeNull();
  expect(mocks.sendMessage).not.toHaveBeenCalled();
  for (const queryKey of workerThreadQueryKeys(threadId))
    expect(invalidate).toHaveBeenCalledWith({ queryKey });
});

it("starts a new worker request after editing a failed follow-up or receiving a receipt", async () => {
  const threadId = "coord-worker-review";
  const submit = mockWorkerInputs(
    task(threadId, false, "queued"),
  ).mockResolvedValueOnce(new Response(null, { status: 503 }));
  showChat(threadId);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  fireEvent.change(composer(), { target: { value: "First" } });
  await act(async () => fireEvent.click(send()));
  expect(composer().value).toBe("First");
  for (let i = 0; i < 2; i++) {
    fireEvent.change(composer(), { target: { value: "Updated" } });
    await act(async () => fireEvent.click(send()));
    expect(composer().value).toBe("");
  }
  const requests = submit.mock.calls.map(([body]) => body);
  expect(requests.map(({ content }) => content)).toEqual([
    "First",
    "Updated",
    "Updated",
  ]);
  expect(new Set(requests.map(({ request_id }) => request_id)).size).toBe(3);
});

it("retires a late receipt without clearing the same text in a different worker", async () => {
  const threadId = "coord-worker-review";
  const nextId = "coord-worker-next";
  const item = task(threadId);
  const receipt = pendingReceipt();
  const submit = mockWorkerInputs(item).mockReturnValueOnce(receipt.promise);
  const view = showChat(threadId);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  const content = "Verify totals";
  fireEvent.change(composer(), { target: { value: content } });
  await act(async () => fireEvent.click(send()));
  expect(submit).toHaveBeenCalledOnce();

  Object.assign(item, task(nextId));
  item.task.id = "next";
  view.switchThread(nextId);
  await waitFor(() => expect(send().disabled).toBe(false));
  fireEvent.change(composer(), { target: { value: content } });
  fireEvent(window, new Event("pagehide"));
  await act(async () => receipt.accept());
  expect(composer().value).toBe(content);
  expect(workerDraft(threadId)).toBeNull();
  expect(workerDraft(nextId)?.text).toBe(content);
  await act(async () => fireEvent.click(send()));
  expect(submit).toHaveBeenCalledTimes(2);
  expect(submit.mock.calls[1]![0].request_id).not.toBe(
    submit.mock.calls[0]![0].request_id,
  );
});

it("queues a follow-up when the worker pauses before the page sees the interrupt", async () => {
  const threadId = "coord-worker-review";
  const item = task(threadId, false, "running");
  const submit = mockWorkerInputs(item);
  showChat(threadId);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  const content = "Check the appendix";
  fireEvent.change(composer(), { target: { value: content } });
  Object.assign(item, pausedTask(threadId, "pause", "interrupt"));
  await act(async () => fireEvent.click(send()));
  expect(submit).toHaveBeenCalledExactlyOnceWith({
    content,
    request_id: expect.any(String),
  });
  expect(mocks.sendMessage).not.toHaveBeenCalled();
  expect(mocks.sendInput).not.toHaveBeenCalled();
  await waitFor(() => expect(replyInput().value).toBe(""));
  expect(workerDraft(threadId)).toBeNull();
});

it("restores the unacknowledged request ID with the worker draft after reopening", async () => {
  const threadId = "coord-worker-review";
  const submit = mockWorkerInputs(task(threadId)).mockRejectedValueOnce(
    new Error("Lost receipt"),
  );
  const view = showChat(threadId);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  fireEvent.change(composer(), { target: { value: "Verify totals" } });
  await act(async () => fireEvent.click(send()));
  view.unmount();
  expect(workerDraft(threadId)?.text).toBe("Verify totals");

  showChat(threadId);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  await waitFor(() => expect(composer().value).toBe("Verify totals"));
  await act(async () => fireEvent.click(send()));
  expect(submit).toHaveBeenCalledTimes(2);
  expect(submit.mock.calls[1]).toEqual(submit.mock.calls[0]);
  expect(workerDraft(threadId)).toBeNull();
});

it.each(["switch", "remount"])(
  "retires a worker draft when its receipt arrives after a %s back to the worker",
  async (navigation) => {
    const id = "coord-worker-review";
    const receipt = pendingReceipt();
    const submit = mockWorkerInputs(task(id)).mockReturnValueOnce(
      receipt.promise,
    );
    const view = showChat(id);
    await screen.findByRole("link", { name: "Back to parent conversation" });
    fireEvent.change(composer(), { target: { value: "Verify totals" } });
    await act(async () => fireEvent.click(send()));
    expect(submit).toHaveBeenCalledOnce();
    if (navigation === "switch") {
      view.switchThread("plain-chat");
      await waitFor(() => expect(composer().value).toBe(""));
      view.switchThread(id);
    } else {
      view.unmount();
      showChat(id);
    }
    await waitFor(() => expect(composer().value).toBe("Verify totals"));
    await act(async () => receipt.accept());
    expect(composer().value).toBe("");
    fireEvent(window, new Event("pagehide"));
    expect(workerDraft(id)).toBeNull();
    expect(submit).toHaveBeenCalledOnce();
  },
);

it("keeps a newer identical draft when the original worker receipt arrives late", async () => {
  const id = "coord-worker-review";
  const original = pendingReceipt();
  const submit = mockWorkerInputs(task(id))
    .mockReturnValueOnce(original.promise)
    .mockResolvedValueOnce(Response.json({ sequence: 1 }))
    .mockRejectedValueOnce(new Error("Lost second receipt"));
  const content = "Verify totals";
  const first = showChat(id);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  fireEvent.change(composer(), { target: { value: content } });
  await act(async () => fireEvent.click(send()));
  first.unmount();

  const reopened = showChat(id);
  await waitFor(() => expect(composer().value).toBe(content));
  await act(async () => fireEvent.click(send()));
  expect(submit.mock.calls[1]).toEqual(submit.mock.calls[0]);
  expect(workerDraft(id)).toBeNull();
  fireEvent.change(composer(), { target: { value: content } });
  await act(async () => fireEvent.click(send()));
  fireEvent(window, new Event("pagehide"));
  const newer = submit.mock.calls[2]![0].request_id;
  expect(newer).not.toBe(submit.mock.calls[0]![0].request_id);
  expect(workerDraft(id)?.workerInput?.requestId).toBe(newer);
  await act(async () => original.accept());
  expect(composer().value).toBe(content);
  reopened.unmount();
  expect(workerDraft(id)?.workerInput?.requestId).toBe(newer);
});

it("scopes the worker Queue lock to the displayed conversation", async () => {
  const id = "coord-worker-review";
  const next = "coord-worker-next";
  const item = task(id, false, "running");
  const first = pendingReceipt();
  const second = pendingReceipt();
  mocks.streaming = true;
  const submit = mockWorkerInputs(item)
    .mockReturnValueOnce(first.promise)
    .mockReturnValueOnce(second.promise);
  const view = showChat(id);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  const queue = () =>
    screen.getByRole("button", { name: enUS.inputBox.queueMode });
  fireEvent.change(composer(), { target: { value: "First" } });
  await act(async () => fireEvent.click(queue()));
  expect(composer().disabled).toBe(true);

  Object.assign(item, task(next, false, "running"));
  item.task.id = "next";
  view.switchThread(next);
  await waitFor(() => expect(composer().disabled).toBe(false));
  fireEvent.change(composer(), { target: { value: "Second" } });
  await act(async () => fireEvent.click(queue()));
  expect(submit).toHaveBeenCalledTimes(2);
  await act(async () => first.accept());
  expect(composer().disabled).toBe(true);
  expect(composer().value).toBe("Second");
  await act(async () => second.accept());
  expect(composer().disabled).toBe(false);
  expect(composer().value).toBe("");
});

it("shows a durable task input until the worker admits it, including after reopening", async () => {
  const id = "coord-worker-review";
  const item = task(id, false, "running");
  const text = "Verify the appendix";
  const path = "/api/coordination/tasks/review/inputs";
  let status = "pending";
  mocks.streaming = true;
  mocks.fetch.mockImplementation(async (url, init) => {
    if (url === path && init.method === "POST") {
      Object.assign(item.task, { latest_input_seq: 120 });
      return Response.json({ sequence: 120 });
    }
    if (url === path + "?after=88&limit=32")
      return Response.json([
        {
          sequence: 118,
          content: "From a run",
          source: "run_input",
          status: "pending",
        },
        {
          sequence: 119,
          content: "Already sent",
          source: "task_api",
          status: "admitted",
        },
        { sequence: 120, content: text, source: "task_api", status },
      ]);
    return Response.json(item);
  });
  const first = showChat(id);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  fireEvent.change(composer(), { target: { value: text } });
  await act(async () =>
    fireEvent.click(
      screen.getByRole("button", { name: enUS.inputBox.queueMode }),
    ),
  );
  const queued = await screen.findByTestId("run-input-item");
  expect(queued.textContent).toContain(text);
  expect(queued.dataset.inputStatus).toBe("pending");
  expect(composer().value).toBe("");
  first.unmount();

  const client = new QueryClient();
  showChat(id, client);
  expect((await screen.findByTestId("run-input-item")).textContent).toContain(
    text,
  );
  status = "not_admitted";
  item.task.status = "failed";
  mocks.streaming = false;
  await act(async () => {
    await client.invalidateQueries({ queryKey: COORDINATION_TASKS_QUERY_KEY });
  });
  await waitFor(() =>
    expect(screen.getByTestId("run-input-item").dataset.inputStatus).toBe(
      "not_applied",
    ),
  );
  expect(
    screen.queryByRole("button", { name: enUS.inputBox.runInputRetry }),
  ).toBeNull();
  status = "admitted";
  item.task.status = "running";
  await act(async () => {
    await client.invalidateQueries({ queryKey: COORDINATION_TASKS_QUERY_KEY });
  });
  await waitFor(() =>
    expect(screen.queryByTestId("run-input-item")).toBeNull(),
  );
});

it("retries a lost queue receipt under the same task input ID after streaming ends", async () => {
  const threadId = "coord-worker-review";
  const client = new QueryClient();
  const item = task(threadId, false, "running");
  mocks.streaming = true;
  const submit = mockWorkerInputs(item).mockRejectedValueOnce(
    new Error("Lost receipt"),
  );
  showChat(threadId, client);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  fireEvent.change(composer(), { target: { value: "Verify totals" } });
  const queue = screen.getByRole("button", { name: enUS.inputBox.queueMode });
  await act(async () => fireEvent.click(queue));
  expect(composer().value).toBe("Verify totals");

  mocks.streaming = false;
  item.task.status = "succeeded";
  await act(async () => {
    await client.refetchQueries({ queryKey: COORDINATION_TASKS_QUERY_KEY });
  });
  await waitFor(() => expect(send().disabled).toBe(false));
  await act(async () => fireEvent.click(send()));
  expect(submit).toHaveBeenCalledTimes(2);
  expect(submit.mock.calls[1]).toEqual(submit.mock.calls[0]);
  expect(mocks.sendInput).not.toHaveBeenCalled();
  expect(workerDraft(threadId)).toBeNull();
});

it("retries an unacknowledged task input under the original ID even after joining its run", async () => {
  const threadId = "coord-worker-review";
  const client = new QueryClient();
  const item = task(threadId);
  const submit = mockWorkerInputs(item).mockRejectedValueOnce(
    new Error("Lost receipt"),
  );
  showChat(threadId, client);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  fireEvent.change(composer(), { target: { value: "Verify totals" } });
  fireEvent(window, new Event("pagehide"));
  await act(async () => fireEvent.click(send()));
  expect(workerDraft(threadId)?.text).toBe("Verify totals");

  mocks.streaming = true;
  item.task.status = "running";
  await act(async () => {
    await client.refetchQueries({ queryKey: COORDINATION_TASKS_QUERY_KEY });
  });
  const queue = await screen.findByRole("button", {
    name: enUS.inputBox.queueMode,
  });
  await act(async () => fireEvent.click(queue));
  expect(submit).toHaveBeenCalledTimes(2);
  expect(submit.mock.calls[1]).toEqual(submit.mock.calls[0]);
  expect(mocks.sendInput).not.toHaveBeenCalled();
  expect(composer().value).toBe("");
  expect(workerDraft(threadId)).toBeNull();
});

it("refreshes the coordination task and follows a run admitted after the input receipt", async () => {
  const threadId = "coord-worker-review";
  const client = new QueryClient();
  const invalidate = rs.spyOn(client, "invalidateQueries");
  const item = task(threadId);
  const submit = mockWorkerInputs(item);
  showChat(threadId, client);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  fireEvent.change(composer(), { target: { value: "Check the numbers" } });
  await act(async () => fireEvent.click(send()));
  expect(submit).toHaveBeenCalledOnce();
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: COORDINATION_TASKS_QUERY_KEY,
  });
  invalidate.mockClear();
  item.task.status = "running";
  item.execution = {
    id: "next",
    status: "running",
    run_id: "new-run",
    pause_kind: null,
  };
  await act(async () => {
    await client.refetchQueries({ queryKey: COORDINATION_TASKS_QUERY_KEY });
  });
  await waitFor(() => {
    for (const queryKey of workerThreadQueryKeys(threadId).slice(1))
      expect(invalidate).toHaveBeenCalledWith({ queryKey });
  });
  invalidate.mockClear();
  await act(async () =>
    mocks.onStreamOptions.mock.lastCall?.[0].onFinish({
      title: "Review",
      messages: [],
    }),
  );
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: COORDINATION_TASKS_QUERY_KEY,
  });
});

it.each(["summary", "receipts", "manual"])(
  "reconciles the accepted sequence after a failed %s read without resubmitting",
  async (failure) => {
    const id = "coord-worker-review";
    mocks.streaming = failure === "receipts";
    const item = task(id, false, mocks.streaming ? "running" : "succeeded");
    item.task.latest_input_seq = 0;
    const client = new QueryClient({
      defaultOptions: { queries: { retryDelay: 0 } },
    });
    const text = "Check the numbers";
    let posts = 0;
    let summaries = 0;
    let receipts = 0;
    let offline = failure === "manual";
    const unavailable = () => new Response(null, { status: 503 });
    mocks.fetch.mockImplementation(async (url, init) => {
      if (init.method === "POST") {
        posts++;
        return Response.json({ sequence: 2 });
      }
      if (url.includes("/inputs?")) {
        receipts++;
        if (failure === "receipts" && receipts === 1) return unavailable();
        return Response.json([
          { sequence: 2, content: text, source: "task_api", status: "pending" },
        ]);
      }
      if (posts) {
        summaries++;
        if (offline || (failure === "summary" && summaries === 1))
          return unavailable();
        if (failure === "summary" && summaries === 2)
          return Response.json(item);
        item.task.latest_input_seq = 2;
      }
      return Response.json(item);
    });
    showChat(id, client);
    await screen.findByRole("link", { name: "Back to parent conversation" });
    fireEvent.change(composer(), { target: { value: text } });
    const submit = mocks.streaming
      ? screen.getByRole("button", { name: enUS.inputBox.queueMode })
      : send();
    await act(async () => fireEvent.click(submit));
    if (offline) {
      const refresh = await screen.findByRole("button", {
        name: enUS.coordinationTasks.retry,
      });
      expect(summaries).toBe(3);
      offline = false;
      await act(async () => fireEvent.click(refresh));
    }
    expect((await screen.findByTestId("run-input-item")).textContent).toContain(
      text,
    );
    expect(composer().value).toBe("");
    expect(posts).toBe(1);
    expect(receipts).toBe(failure === "receipts" ? 2 : 1);
    expect(summaries).toBe(
      failure === "summary" ? 3 : failure === "manual" ? 4 : 1,
    );
  },
);

it("discovers remote queue receipts while streaming and stops polling after completion", async () => {
  const id = "coord-worker-review";
  const item = task(id, false, "running");
  item.task.latest_input_seq = 0;
  const client = new QueryClient({
    defaultOptions: { queries: { staleTime: Infinity, retry: false } },
  });
  client.setQueryData(
    [...COORDINATION_TASKS_QUERY_KEY, null, "worker", id],
    item,
  );
  let latest = 0;
  let done = false;
  mocks.streaming = true;
  mocks.fetch.mockImplementation(async (url) => {
    if (url.includes("/inputs?")) {
      return Response.json([
        {
          sequence: latest,
          source: "task_api",
          content: "Queued elsewhere",
          status: latest === 1 || done ? "admitted" : "pending",
        },
      ]);
    }
    return Response.json({
      ...item,
      task: {
        ...item.task,
        latest_input_seq: latest,
        status: done ? "succeeded" : "running",
      },
    });
  });
  rs.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  const view = showChat(id, client);
  const tick = () =>
    act(() => {
      rs.advanceTimersByTime(2600);
    });
  try {
    expect(screen.queryByTestId("run-input-item")).toBeNull();
    latest = 1;
    tick();
    await waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(([url]) => url.includes("/inputs?")),
      ).toBe(true),
    );
    expect(screen.queryByTestId("run-input-item")).toBeNull();
    latest = 2;
    tick();
    expect((await screen.findByTestId("run-input-item")).textContent).toContain(
      "Queued elsewhere",
    );
    done = true;
    tick();
    await waitFor(() =>
      expect(screen.queryByTestId("run-input-item")).toBeNull(),
    );
    mocks.fetch.mockClear();
    act(() => {
      rs.advanceTimersByTime(10100);
    });
    expect(mocks.fetch).not.toHaveBeenCalled();
  } finally {
    view.unmount();
    client.clear();
    rs.useRealTimers();
  }
});

it("polls an expanded worker while its stream is inactive", async () => {
  const threadId = "coord-worker-review";
  mocks.fetch
    .mockResolvedValueOnce(Response.json(task(threadId, false, "queued")))
    .mockResolvedValueOnce(Response.json(task(threadId)));
  showChat(threadId);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  expect(screen.queryByText("Sending will reopen this worker")).toBeNull();
  await screen.findByText(
    "Sending will reopen this worker",
    {},
    { timeout: 4000 },
  );
  expect(mocks.fetch).toHaveBeenCalledTimes(2);
});

it("preserves a saved suggestion placeholder at its original worker draft offset", async () => {
  const threadId = "coord-worker-review";
  const key = buildComposerDraftKey({ userId: "owner", threadId });
  const placeholder = "[topic]";
  const text = `${referenceToken("conversation", threadId, "Review")} ${placeholder}`;
  const draft = {
    text,
    skillName: null,
    suggestionPlaceholder: {
      text: placeholder,
      start: text.indexOf(placeholder),
      end: text.length,
    },
  };
  writeComposerDraft(window.sessionStorage, key, draft);
  mocks.fetch.mockResolvedValueOnce(Response.json(task(threadId)));
  showChat(threadId);
  await screen.findByTestId("conversation-reference-chip");
  window.sessionStorage.removeItem(key);
  await waitFor(() =>
    expect(readComposerDraft(window.sessionStorage, key)).toMatchObject(draft),
  );
});

function approvalRequests(): HitlApprovalRequest[] {
  return [
    {
      version: 1,
      kind: "hitl_approval",
      request_id: "approval",
      actions: [
        {
          tool_call_id: "call",
          tool_name: "write_file",
          args_summary: "Save the review",
          request_id: "approval",
        },
      ],
      allowed_decisions: ["approve", "reject"],
      pending_tool_call_ids: ["call"],
    },
  ];
}

it("offers only rejection when the worker recovers a checkpoint approval", async () => {
  const threadId = "coord-worker-review";
  const item = task(threadId, false, "running");
  const [request] = approvalRequests();
  mocks.approvalRequests = [request!];
  item.waiting_for_input = true;
  item.execution = {
    id: "recovered",
    run_id: "retry",
    status: "waiting_for_input",
    pause_kind: "interrupt",
    pending_input: {
      kind: "hitl_approval",
      request: { ...request!, allowed_decisions: ["reject"] },
    },
  };
  mocks.fetch.mockResolvedValueOnce(Response.json(item));
  showChat(threadId);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
  expect(
    screen.getByRole<HTMLButtonElement>("button", { name: "Reject" }).disabled,
  ).toBe(false);
});

it("keeps approvals read-only until the lookup confirms an authorized worker", async () => {
  const threadId = "coord-worker-review";
  const item = task(threadId, false, "running");
  mocks.approvalRequests = approvalRequests();
  let finish!: (response: Response) => void;
  mocks.fetch.mockReturnValueOnce(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  showChat(threadId);
  const approve = () =>
    screen.getByRole<HTMLButtonElement>("button", { name: "Approve" });
  expect(approve().disabled).toBe(true);
  fireEvent.click(approve());
  expect(mocks.submitHitlApproval).not.toHaveBeenCalled();
  await act(async () => finish(Response.json(item)));
  await waitFor(() => expect(approve().disabled).toBe(false));
  fireEvent.click(approve());
  fireEvent.click(screen.getByRole("button", { name: "Submit decisions" }));
  await waitFor(() =>
    expect(mocks.submitHitlApproval).toHaveBeenCalledExactlyOnceWith(
      threadId,
      mocks.approvalRequests[0],
      [expect.objectContaining({ option_id: "approve" })],
    ),
  );
  expect(mocks.sendMessage).not.toHaveBeenCalled();
});

it("disables approval and clarification card submission when runs cannot be created", async () => {
  const threadId = "coord-worker-review";
  mocks.permissions = ["runs:read"];
  mocks.messages = clarificationMessages("question");
  mocks.approvalRequests = approvalRequests();
  mocks.fetch.mockResolvedValueOnce(
    Response.json(task(threadId, false, "running")),
  );
  showChat(threadId);
  await screen.findByRole("link", { name: "Back to parent conversation" });
  const clarification = within(screen.getByTestId("human-input-card"));
  const approval = within(screen.getByTestId("tool-approval-card"));
  expect(
    clarification.getByRole<HTMLButtonElement>("button", {
      name: enUS.humanInput.submit,
    }).disabled,
  ).toBe(true);
  expect(
    approval.getByRole<HTMLButtonElement>("button", {
      name: enUS.humanInput.approval.approveAll,
    }).disabled,
  ).toBe(true);
});
