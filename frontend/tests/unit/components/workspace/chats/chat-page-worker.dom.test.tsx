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
import type { ReactNode } from "react";

import { PromptInputProvider } from "@/components/ai-elements/prompt-input";
import { TooltipProvider } from "@/components/ui/tooltip";
import ChatPage from "@/components/workspace/chats/chat-page";
import { WorkerPanelProvider } from "@/components/workspace/coordination/context";
import { MessageList } from "@/components/workspace/messages/message-list";
import type { TaskSummary } from "@/core/coordination";
import { I18nProvider } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import type { MessageGroup } from "@/core/messages/utils";
import { stageProjectAttachment } from "@/core/projects/composer-attach";
import {
  buildComposerDraftKey,
  writeComposerDraft,
} from "@/core/threads/composer-draft";

const mocks = rs.hoisted(() => ({
  fetch: rs.fn<(url: string, init: RequestInit) => Promise<Response>>(),
  sendMessage: rs.fn(async () => undefined),
  sendInput: rs.fn(async () => undefined),
  prepareModel: rs.fn(async () => undefined),
  streaming: false,
  threadId: "",
  permissions: ["runs:read", "runs:create"],
  search: new URLSearchParams(),
}));

rs.mock("next/navigation", () => ({
  useParams: () => ({ thread_id: mocks.threadId }),
  usePathname: () => `/workspace/chats/${mocks.threadId}`,
  useSearchParams: () => mocks.search,
  useRouter: () => ({ replace: () => undefined }),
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
    useThreadStream: () => ({
      thread: {
        messages,
        values: {},
        isLoading: mocks.streaming,
        getMessagesMetadata: () => undefined,
      },
      approvalRequests: [],
      runInputs: [],
      canSendInput: mocks.streaming,
      sendMessage: mocks.sendMessage,
      sendInput: mocks.sendInput,
    }),
    useThreadMetadata: () => ({ data: undefined }),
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
rs.mock("@/components/workspace/chats/chat-box", () => ({
  ChatBox: ({
    allowWorkerReferences,
    children,
  }: {
    allowWorkerReferences?: boolean;
    children: ReactNode;
  }) => (
    <WorkerPanelProvider
      tasks={[]}
      onOpen={() => undefined}
      allowWorkerReferences={allowWorkerReferences}
    >
      {children}
    </WorkerPanelProvider>
  ),
}));
rs.mock("@/components/workspace/artifacts", () => ({
  ArtifactTrigger: () => null,
}));
rs.mock("@/components/workspace/coordination/session-relations-card", () => ({
  ThreadWorkersTrigger: () => null,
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
  mocks.prepareModel.mockClear();
  mocks.streaming = false;
  mocks.permissions = ["runs:read", "runs:create"];
});

function showChat(threadId: string) {
  mocks.threadId = threadId;
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <I18nProvider initialLocale="en-US">
        <TooltipProvider>
          <PromptInputProvider>
            <ChatPage />
          </PromptInputProvider>
        </TooltipProvider>
      </I18nProvider>
    </QueryClientProvider>,
  );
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

it("hides replay actions while looking up a worker and after confirming a managed thread", async () => {
  const threadId = "coord-worker-review";
  mocks.fetch.mockResolvedValueOnce(Response.json(task(threadId)));
  showChat(threadId);
  expectReplayHidden();
  await screen.findByRole("link", { name: "Back to parent conversation" });
  expectReplayHidden();
  expect(send().disabled).toBe(false);
});

it("sends literal text from the settled worker composer without attachments or references", async () => {
  const threadId = "coord-worker-review";
  mocks.fetch.mockResolvedValueOnce(Response.json(task(threadId)));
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
  fireEvent.click(send());
  await waitFor(() =>
    expect(mocks.sendMessage).toHaveBeenCalledExactlyOnceWith(
      threadId,
      { text: "/goal Review @meeting", files: [] },
      expect.anything(),
      expect.objectContaining({ onSent: expect.any(Function) }),
    ),
  );
  expect(mocks.prepareModel).not.toHaveBeenCalled();
});

it("keeps a saved draft available when its references and project files block a worker send", async () => {
  const threadId = "coord-worker-draft";
  mocks.fetch.mockResolvedValueOnce(Response.json(task(threadId)));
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
  expect(editor.textContent).toBe("Consider this");

  fireEvent.click(
    screen.getByRole("button", { name: enUS.inputBox.removeProjectAttachment }),
  );
  await act(async () => fireEvent.click(send()));
  await waitFor(() =>
    expect(mocks.sendMessage).toHaveBeenCalledExactlyOnceWith(
      threadId,
      { text: "Consider this", files: [] },
      expect.anything(),
      expect.anything(),
    ),
  );
});

it("queues only text from the active managed worker composer", async () => {
  const threadId = "coord-worker-review";
  mocks.streaming = true;
  mocks.fetch.mockResolvedValueOnce(
    Response.json(task(threadId, false, "running")),
  );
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
    expect(mocks.sendInput).toHaveBeenCalledExactlyOnceWith(
      "Include 2025",
      "queue",
      [],
    ),
  );
  await waitFor(() => expect(input.value).toBe(""));
  expect(mocks.sendMessage).not.toHaveBeenCalled();
});

it("restores attachments, mentions, and Steer and Queue after a worker lookup returns 404", async () => {
  const threadId = "coord-worker-meeting";
  mocks.streaming = true;
  mocks.fetch
    .mockResolvedValueOnce(
      Response.json({ detail: "Task not found" }, { status: 404 }),
    )
    .mockResolvedValueOnce(
      Response.json({ tasks: [], total: 0, limit: 100, offset: 0 }),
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
  mocks.fetch
    .mockResolvedValueOnce(
      Response.json({ detail: "Task not found" }, { status: 404 }),
    )
    .mockResolvedValueOnce(
      Response.json({ tasks: [childWorker], total: 1, limit: 100, offset: 0 }),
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
  expect(
    await screen.findByRole("option", { name: /Review/ }),
  ).toBeDefined();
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
