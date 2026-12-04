import type { Message } from "@langchain/langgraph-sdk";
import { afterEach, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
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
import { MessageList } from "@/components/workspace/messages/message-list";
import type { TaskSummary } from "@/core/coordination";
import { I18nProvider } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import type { MessageGroup } from "@/core/messages/utils";

const mocks = rs.hoisted(() => ({
  fetch: rs.fn<(url: string, init: RequestInit) => Promise<Response>>(),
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
rs.mock("@/core/api/fetcher", () => ({ fetch: mocks.fetch }));
rs.mock("@/core/features", () => ({
  useBrowserControlEnabled: () => ({ enabled: false }),
  useKnowledgeBaseEnabled: () => ({ scopeSelectionEnabled: false }),
}));
rs.mock("@/core/models/hooks", () => ({
  useModels: () => ({ models: [], tokenUsageEnabled: false }),
}));
rs.mock("@/core/models/use-model-control", () => ({
  useModelControl: () => ({ busy: false }),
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
        isLoading: false,
        getMessagesMetadata: () => undefined,
      },
      approvalRequests: [],
      runInputs: [],
    }),
    useThreadMetadata: () => ({ data: undefined }),
    useThreadTokenUsage: () => ({}),
    useBranchThread: () => ({ isPending: false }),
  };
});
rs.mock("@/components/workspace/chats/chat-box", () => ({
  ChatBox: ({ children }: { children: ReactNode }) => children,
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
rs.mock("@/components/workspace/input-box", () => ({
  InputBox: ({
    canCreateRuns,
    inputLocked,
  }: {
    canCreateRuns: boolean;
    inputLocked: boolean;
  }) => (
    <button type="button" disabled={!canCreateRuns || inputLocked}>
      Send follow-up
    </button>
  ),
}));

afterEach(() => {
  cleanup();
  mocks.fetch.mockReset();
  mocks.permissions = ["runs:read", "runs:create"];
});

function showChat(threadId: string) {
  mocks.threadId = threadId;
  return render(
    <QueryClientProvider client={new QueryClient()}>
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

function task(threadId: string, authorizationRequired = false): TaskSummary {
  return {
    task: {
      id: "review",
      parent_thread_id: "parent",
      parent_run_id: "parent-run",
      title: "Review",
      objective: "Review the plan",
      status: authorizationRequired ? "running" : "succeeded",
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

it("hides replay actions while looking up a worker and after confirming a managed thread", async () => {
  const threadId = "coord-worker-review";
  mocks.fetch.mockResolvedValueOnce(Response.json(task(threadId)));
  showChat(threadId);
  expectReplayHidden();
  await screen.findByRole("link", { name: "Back to parent conversation" });
  expectReplayHidden();
  expect(
    screen.getByRole<HTMLButtonElement>("button", { name: "Send follow-up" })
      .disabled,
  ).toBe(false);
});

it("restores ordinary replay actions after a worker-prefixed thread returns 404", async () => {
  const threadId = "coord-worker-meeting";
  mocks.fetch
    .mockResolvedValueOnce(
      Response.json({ detail: "Task not found" }, { status: 404 }),
    )
    .mockResolvedValueOnce(
      Response.json({ tasks: [], total: 0, limit: 100, offset: 0 }),
    );
  showChat(threadId);
  expectReplayHidden();
  for (const name of [enUS.common.editAndRerun, enUS.common.regenerate]) {
    const action = await screen.findByRole<HTMLButtonElement>("button", {
      name,
    });
    expect(action.disabled).toBe(false);
  }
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
  const send = screen.getByRole<HTMLButtonElement>("button", {
    name: "Send follow-up",
  });
  expect(send.disabled).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Renew authorization" }));
  await waitFor(() => expect(send.disabled).toBe(false));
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
  expect(
    screen.getByRole<HTMLButtonElement>("button", { name: "Send follow-up" })
      .disabled,
  ).toBe(true);
});
