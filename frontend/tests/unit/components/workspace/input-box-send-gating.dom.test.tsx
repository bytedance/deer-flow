import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  type RenderOptions,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ComponentProps, ReactNode } from "react";
import { toast } from "sonner";

import { PromptInputProvider } from "@/components/ai-elements/prompt-input";
import { InputBox } from "@/components/workspace/input-box";
import { ThreadContext } from "@/components/workspace/messages/context";
import { SidecarProvider, useSidecar } from "@/components/workspace/sidecar";
import { AuthProvider } from "@/core/auth/AuthProvider";
import { DEFAULT_LOCALE, type Locale } from "@/core/i18n";
import { I18nProvider } from "@/core/i18n/context";
import {
  buildComposerDraftKey,
  writeComposerDraft,
} from "@/core/threads/composer-draft";
import { useThreadTokenUsage } from "@/core/threads/hooks";

rs.mock("next/navigation", () => ({
  useRouter: () => ({ push: rs.fn(), replace: rs.fn(), refresh: rs.fn() }),
  usePathname: () => "/workspace",
  useSearchParams: () => new URLSearchParams(),
}));

// The composer's model selector is irrelevant to send gating; keep the
// react-query + network machinery out of the way entirely.
rs.mock("@/core/models/hooks", () => ({
  useModels: () => ({
    models: [],
    tokenUsageEnabled: false,
    isLoading: false,
    isFetching: false,
    error: null,
    refetch: rs.fn(),
  }),
}));

function getSubmitButton(container: HTMLElement): HTMLButtonElement {
  const button = container.querySelector('button[type="submit"]');
  if (!(button instanceof HTMLButtonElement)) {
    throw new Error("submit button not rendered");
  }
  return button;
}

function typeText(container: HTMLElement, value: string): void {
  const textarea = container.querySelector("textarea");
  if (!(textarea instanceof HTMLTextAreaElement)) {
    throw new Error("composer textarea not rendered");
  }
  fireEvent.change(textarea, { target: { value } });
}

type ComposerSubmit = NonNullable<ComponentProps<typeof InputBox>["onSubmit"]>;

function renderComposer({
  canCreateRuns,
  onSubmit,
  onPrepareThread,
  onGoalChange,
  isWelcomeMode = false,
  locale = DEFAULT_LOCALE,
  latestReply,
  wrapper,
}: {
  canCreateRuns?: boolean;
  onSubmit: ComposerSubmit;
  onPrepareThread?: () => void | Promise<void>;
  onGoalChange?: () => void;
  isWelcomeMode?: boolean;
  locale?: Locale;
  latestReply?: string;
  wrapper?: RenderOptions["wrapper"];
}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const messages = latestReply
    ? [{ id: "reply-1", type: "ai", content: latestReply }]
    : [];
  const tree = (
    status: "ready" | "streaming" | "error",
    threadId = "thread-1",
    modelName?: string,
  ): ReactNode => (
    <I18nProvider initialLocale={locale}>
      <QueryClientProvider client={queryClient}>
        <AuthProvider
          initialUser={{
            id: "user-1",
            email: "user@example.test",
            system_role: "user",
            needs_setup: false,
            oauth_provider: null,
          }}
        >
          <ThreadContext.Provider
            value={{ thread: { messages } as never, isMock: !latestReply }}
          >
            <PromptInputProvider>
              <InputBox
                threadId={threadId}
                status={status}
                context={{ mode: "flash", model_name: modelName }}
                onSubmit={onSubmit}
                canCreateRuns={canCreateRuns}
                onPrepareThread={onPrepareThread}
                onGoalChange={onGoalChange}
                isWelcomeMode={isWelcomeMode}
              />
            </PromptInputProvider>
          </ThreadContext.Provider>
        </AuthProvider>
      </QueryClientProvider>
    </I18nProvider>
  );
  const rendered = render(tree(latestReply ? "streaming" : "ready"), {
    wrapper,
  });
  return {
    ...rendered,
    queryClient,
    waitForConfig: () =>
      waitFor(() =>
        expect(queryClient.getQueryData(["suggestionsConfig"])).toMatchObject({
          enabled: true,
        }),
      ),
    showThread: (...args: Parameters<typeof tree>) =>
      rendered.rerender(tree(...args)),
  };
}

beforeEach(() => {
  window.sessionStorage.clear();
});

afterEach(() => {
  rs.restoreAllMocks();
  rs.unstubAllGlobals();
  cleanup();
});

function submitForm(container: HTMLElement, text: string) {
  typeText(container, text);
  const form = container.querySelector("form");
  if (!(form instanceof HTMLFormElement)) {
    throw new Error("composer form not rendered");
  }
  fireEvent.submit(form);
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

function mockCommandRequests(
  events: string[] = [],
  followup?: string | Promise<string | null>,
  configReady?: Promise<void>,
) {
  const fetchMock = rs.fn(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const url =
        typeof input === "string"
          ? input
          : input instanceof URL
            ? input.href
            : input.url;
      const isCommand = url.endsWith("/goal") || url.endsWith("/compact");
      if (isCommand) {
        events.push(init?.method ?? "GET");
        return Response.json({ goal: null, compacted: true });
      }
      if (url.endsWith("/skills")) return Response.json({ skills: [] });
      if (followup && url.endsWith("/suggestions/config")) {
        if (configReady) await configReady;
        return Response.json({ enabled: true });
      }
      if (followup && url.endsWith("/suggestions")) {
        events.push(url);
        const suggestion = await followup;
        return Response.json({ suggestions: suggestion ? [suggestion] : [] });
      }
      return Response.json({});
    },
  );
  rs.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

const UNFINISHED_TEMPLATE_MESSAGE =
  "Replace the suggestion placeholder before sending.";

describe("InputBox follow-up suggestions", () => {
  it("requests follow-ups once when config arrives after the reply", async () => {
    const config = deferred<void>();
    const requests: string[] = [];
    mockCommandRequests(requests, "What next?", config.promise);
    const { showThread } = renderComposer({
      onSubmit: rs.fn(),
      latestReply: "Done",
    });

    showThread("ready");
    expect(requests).toEqual([]);
    config.resolve();
    await screen.findByPlaceholderText("What next?");
    expect(requests).toEqual([
      expect.stringContaining("/threads/thread-1/suggestions"),
    ]);
  });

  it("drops a pending reply when switching threads before config loads", async () => {
    const config = deferred<void>();
    const requests: string[] = [];
    mockCommandRequests(requests, "What next?", config.promise);
    const { showThread, waitForConfig } = renderComposer({
      onSubmit: rs.fn(),
      latestReply: "Done",
    });

    showThread("ready");
    showThread("ready", "thread-2");
    config.resolve();
    await waitForConfig();
    expect(requests).toEqual([]);

    showThread("streaming", "thread-2");
    showThread("ready", "thread-2");
    await screen.findByPlaceholderText("What next?");
    expect(requests).toEqual([
      expect.stringContaining("/threads/thread-2/suggestions"),
    ]);
  });

  it.each(["error", "stop"] as const)(
    "skips follow-ups after %s",
    async (reason) => {
      const requests: string[] = [];
      mockCommandRequests(requests, "What next?");
      const { showThread, waitForConfig } = renderComposer({
        onSubmit: rs.fn(),
        latestReply: "Partial",
      });
      await waitForConfig();

      if (reason === "stop") {
        fireEvent.click(
          screen.getByRole("button", { name: "Stop current task" }),
        );
      } else {
        showThread("error");
      }
      showThread("ready");
      expect(requests).toEqual([]);
    },
  );

  it("does not apply a late follow-up response to another thread", async () => {
    const reply = deferred<string>();
    const requests: string[] = [];
    mockCommandRequests(requests, reply.promise);
    const { showThread, waitForConfig } = renderComposer({
      onSubmit: rs.fn(),
      latestReply: "Done",
    });
    await waitForConfig();
    showThread("ready");
    await waitFor(() => expect(requests).toHaveLength(1));
    showThread("ready", "thread-2");
    await act(async () => {
      reply.resolve("Old question");
    });
    expect(screen.queryByPlaceholderText("Old question")).toBeNull();
  });

  it.each([null, "/goal next", "@[notes](ref:file:notes)"])(
    "keeps the ordinary placeholder for an empty or unsafe result (%s)",
    async (value) => {
      const reply = deferred<string | null>();
      const requests: string[] = [];
      mockCommandRequests(requests, reply.promise);
      const { showThread } = renderComposer({
        onSubmit: rs.fn(),
        latestReply: "Done",
      });
      const input = screen.getByRole<HTMLTextAreaElement>("textbox");
      const placeholder = input.placeholder;
      showThread("ready");
      await waitFor(() => expect(requests).toHaveLength(1));
      await act(async () => {
        reply.resolve(value);
      });
      expect(input.placeholder).toBe(placeholder);
      expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
    },
  );

  it.each(["Tab", "click", "Escape", "type"])(
    "keeps inline suggestions out of the draft: %s",
    async (action) => {
      const text = "Show another example";
      const fetchMock = mockCommandRequests([], text);
      const onSubmit = rs.fn();
      const { showThread } = renderComposer({
        onSubmit,
        latestReply: "Answer",
      });
      showThread("ready");
      const input = screen.getByRole<HTMLTextAreaElement>("textbox");
      const button = await screen.findByRole("button", { name: "Accept" });
      expect(input.placeholder).toBe(text);
      expect(input.value).toBe("");
      expect(screen.queryByRole("button", { name: text })).toBeNull();
      fireEvent.keyDown(input, { key: "Tab", shiftKey: true });
      fireEvent.keyDown(input, { key: "Tab", keyCode: 229 });
      fireEvent.compositionStart(input);
      fireEvent.keyDown(input, { key: "Tab" });
      fireEvent.compositionEnd(input);
      expect(input.value).toBe("");
      if (action === "click") fireEvent.click(button);
      else if (action === "type")
        fireEvent.change(input, { target: { value: "Other" } });
      else fireEvent.keyDown(input, { key: action });
      const accepted = action === "Tab" || action === "click";
      expect(input.value).toBe(
        accepted ? text : action === "type" ? "Other" : "",
      );
      if (accepted) expect(input.selectionStart).toBe(text.length);
      expect(onSubmit).not.toHaveBeenCalled();
      fireEvent.change(input, { target: { value: "" } });
      expect(input.placeholder).not.toBe(text);
      const calls = fetchMock.mock.calls.filter(
        ([url]) => typeof url === "string" && url.endsWith("/suggestions"),
      );
      expect(calls).toHaveLength(1);
      expect(JSON.parse(calls[0]?.[1]?.body as string)).toEqual({
        messages: [{ role: "assistant", content: "Answer" }],
      });
    },
  );

  it.each(["typing", "attachment"])(
    "discards a pending suggestion after %s",
    async (action) => {
      const pending = deferred<string>();
      const requests: string[] = [];
      mockCommandRequests(requests, pending.promise);
      const { showThread } = renderComposer({
        onSubmit: rs.fn(),
        latestReply: "Answer",
      });
      showThread("ready");
      const input = screen.getByRole<HTMLTextAreaElement>("textbox");
      await waitFor(() => expect(requests).toHaveLength(1));
      if (action === "typing") {
        fireEvent.change(input, { target: { value: " " } });
        fireEvent.change(input, { target: { value: "" } });
      } else {
        rs.spyOn(URL, "createObjectURL").mockReturnValue("blob:notes");
        rs.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
        fireEvent.change(screen.getByLabelText("Upload files"), {
          target: { files: [new File(["hi"], "notes.txt")] },
        });
        fireEvent.click(
          screen.getByRole("button", { name: "Remove attachment: notes.txt" }),
        );
      }
      await act(async () => {
        pending.resolve("Too late");
      });
      expect(input.placeholder).not.toBe("Too late");
    },
  );

  it.each(["visible", "pending"])(
    "discards a %s suggestion when adding a conversation quote",
    async (state) => {
      function AddQuote() {
        const { addContextToConversation } = useSidecar();
        return (
          <button
            onClick={() =>
              addContextToConversation({
                type: "referenced_message",
                label: "Reply",
                role: "assistant",
                content: "Answer",
              })
            }
          >
            Add quote
          </button>
        );
      }
      const pending = deferred<string>();
      const requests: string[] = [];
      mockCommandRequests(requests, pending.promise);
      const { showThread } = renderComposer({
        onSubmit: rs.fn(),
        latestReply: "Answer",
        wrapper: ({ children }) => (
          <SidecarProvider
            parentThreadId="thread-1"
            context={{ thread_id: "thread-1", mode: "flash" }}
          >
            <AddQuote />
            {children}
          </SidecarProvider>
        ),
      });
      showThread("ready");
      await waitFor(() => expect(requests).toHaveLength(1));
      if (state === "visible") {
        pending.resolve("What next?");
        await screen.findByPlaceholderText("What next?");
      }

      const input = screen.getByRole<HTMLTextAreaElement>("textbox");
      fireEvent.click(screen.getByRole("button", { name: "Add quote" }));
      expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
      fireEvent.keyDown(input, { key: "Tab" });
      expect(input.value).toBe("");
      fireEvent.click(screen.getByLabelText("Clear selected references"));
      if (state === "pending")
        await act(async () => pending.resolve("What next?"));
      expect(input.placeholder).not.toBe("What next?");
      expect(requests).toHaveLength(1);
    },
  );

  it.each(["pending", "visible"])(
    "discards a %s suggestion when switching models",
    async (state) => {
      const reply = deferred<string>();
      const requests: string[] = [];
      const fetchMock = mockCommandRequests(requests, reply.promise);
      const { showThread } = renderComposer({
        onSubmit: rs.fn(),
        latestReply: "Answer",
      });
      showThread("ready", "thread-1", "model-a");
      await waitFor(() => expect(requests).toHaveLength(1));
      const request = fetchMock.mock.calls.find(
        ([url]) => url === requests[0],
      )?.[1];
      expect(JSON.parse(request?.body as string)).toMatchObject({
        model_name: "model-a",
      });
      if (state === "visible") {
        reply.resolve("From A");
        await screen.findByPlaceholderText("From A");
      }

      showThread("ready", "thread-1", "model-b");
      if (state === "pending") {
        expect(request?.signal?.aborted).toBe(true);
        await act(async () => reply.resolve("From A"));
      }
      const input = screen.getByRole<HTMLTextAreaElement>("textbox");
      expect(input.placeholder).not.toBe("From A");
      expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
      fireEvent.keyDown(input, { key: "Tab" });
      expect(input.value).toBe("");
      expect(requests).toHaveLength(1);
    },
  );

  it("keeps the suggestion when searching the model picker", async () => {
    mockCommandRequests([], "What next?");
    const { container, showThread } = renderComposer({
      onSubmit: rs.fn(),
      latestReply: "Answer",
    });
    showThread("ready");
    const input =
      await screen.findByPlaceholderText<HTMLTextAreaElement>("What next?");
    fireEvent.click(container.querySelector('button[aria-haspopup="dialog"]')!);
    const search = await screen.findByRole("textbox", {
      name: "Search models…",
    });
    fireEvent.input(search, { target: { value: "beta" } });
    fireEvent.keyDown(search, { key: "Escape" });
    expect(input.placeholder).toBe("What next?");
    fireEvent.keyDown(input, { key: "Tab" });
    expect(input.value).toBe("What next?");
  });

  it("resets suggestion deduplication when leaving a thread", async () => {
    const requests: string[] = [];
    mockCommandRequests(requests, "Follow up");
    const { showThread } = renderComposer({
      onSubmit: rs.fn(),
      latestReply: "Answer",
    });
    showThread("ready");
    await screen.findByPlaceholderText("Follow up");

    showThread("ready", "thread-2");
    expect(screen.queryByPlaceholderText("Follow up")).toBeNull();

    // Re-enter during a fresh stream that reuses the fixture's reply ID.
    showThread("streaming", "thread-1");
    showThread("ready");
    await screen.findByPlaceholderText("Follow up");
    expect(requests).toHaveLength(2);
  });

  it("ignores a late result from a different thread with the same message id", async () => {
    const pending = deferred<string>();
    const requests: string[] = [];
    mockCommandRequests(requests, pending.promise);
    const { showThread } = renderComposer({
      onSubmit: rs.fn(),
      latestReply: "Answer",
    });
    showThread("ready");
    await waitFor(() => expect(requests).toHaveLength(1));
    mockCommandRequests([], "Second thread");
    showThread("streaming", "thread-2");
    showThread("ready", "thread-2");
    const input = await screen.findByPlaceholderText("Second thread");
    await act(async () => {
      pending.resolve("First thread");
    });
    expect(input.getAttribute("placeholder")).toBe("Second thread");
  });

  it("drops the pending reply if the draft was edited before config loaded", async () => {
    const config = deferred<void>();
    const requests: string[] = [];
    mockCommandRequests(requests, "Too late", config.promise);
    const { showThread, waitForConfig } = renderComposer({
      onSubmit: rs.fn(),
      latestReply: "Answer",
    });
    showThread("ready");
    const input = screen.getByRole("textbox");
    fireEvent.change(input, { target: { value: "Start typing" } });
    fireEvent.change(input, { target: { value: "" } });
    config.resolve();
    await waitForConfig();
    expect(requests).toEqual([]);
  });

  it("does not suggest over a restored draft or submit its unfinished field", async () => {
    const field = "[topic]";
    const text = `  Research ${field}  `;
    const start = text.indexOf(field);
    writeComposerDraft(
      window.sessionStorage,
      buildComposerDraftKey({ userId: "user-1", threadId: "thread-1" }),
      {
        text,
        skillName: null,
        suggestionPlaceholder: {
          start,
          end: start + field.length,
          text: field,
        },
      },
    );
    const requests: string[] = [];
    mockCommandRequests(requests, "Compare two examples");
    const warn = rs.spyOn(toast, "warning");
    const onSubmit = rs.fn();
    const { showThread, waitForConfig } = renderComposer({
      onSubmit,
      latestReply: "Happy to help.",
    });
    const textarea = screen.getByRole<HTMLTextAreaElement>("textbox");
    await waitFor(() => expect(textarea.value).toBe(text));
    await waitForConfig();
    showThread("ready");
    expect(requests).toEqual([]);
    fireEvent.submit(textarea.form!);

    await waitFor(() =>
      expect(warn).toHaveBeenCalledWith(UNFINISHED_TEMPLATE_MESSAGE),
    );
    expect(onSubmit).not.toHaveBeenCalled();
    expect(textarea.value).toBe(text);
  });
});

describe("InputBox /compact usage refresh", () => {
  it.each([
    { compacted: false, pendingRead: "initial", refreshed: false },
    { compacted: false, pendingRead: "ordinary", refreshed: false },
    { compacted: false, pendingRead: "ordinary", refreshed: true },
    { compacted: false, pendingRead: "overlap", refreshed: false },
    { compacted: true, pendingRead: "initial", refreshed: false },
    { compacted: true, pendingRead: "initial", refreshed: true },
    { compacted: true, pendingRead: "ordinary", refreshed: false },
    { compacted: true, pendingRead: "overlap", refreshed: false },
    { compacted: true, pendingRead: "overlap", refreshed: true },
  ])(
    "keeps totals and expires only obsolete context (compacted=$compacted, pending=$pendingRead, refreshed=$refreshed)",
    async ({ compacted, pendingRead, refreshed }) => {
      const initial = pendingRead === "initial";
      const overlap = pendingRead === "overlap";
      const context = {
        token_count: 1000,
        max_context_tokens: 4000,
        percentage: 25,
      };
      const usage = (total: number, percentage = 25) =>
        Response.json({
          thread_id: "thread-1",
          total_tokens: total,
          context_usage: { ...context, percentage },
        });
      const pending = deferred<Response>();
      const older = deferred<Response>();
      const replies = [
        ...(initial ? [] : [usage(100)]),
        ...(overlap ? [older.promise] : []),
        pending.promise,
        ...(initial && !compacted
          ? []
          : [refreshed ? usage(192, 10) : new Response(null, { status: 503 })]),
        usage(201, 12),
      ];
      const fetchMock = mockCommandRequests();
      const fallback = fetchMock.getMockImplementation()!;
      fetchMock.mockImplementation(async (input, init) => {
        const url = input instanceof Request ? input.url : input.toString();
        if (url.endsWith("/token-usage")) return replies.shift()!;
        if (url.endsWith("/compact")) return Response.json({ compacted });
        return fallback(input, init);
      });
      const { container, queryClient } = renderComposer({ onSubmit: rs.fn() });
      const { result } = renderHook(() => useThreadTokenUsage("thread-1"), {
        wrapper: ({ children }) => (
          <QueryClientProvider client={queryClient}>
            {children}
          </QueryClientProvider>
        ),
      });
      if (!initial)
        await waitFor(() =>
          expect(result.current.data?.total_tokens).toBe(100),
        );
      if (overlap) void result.current.refetch();
      const read = initial ? undefined : result.current.refetch();
      submitForm(container, "/compact");
      await waitFor(() => {
        expect(container.querySelector("textarea")?.value).toBe("");
        expect(replies).toHaveLength(1);
      });
      if (refreshed) {
        await waitFor(() =>
          expect(result.current.data?.total_tokens).toBe(192),
        );
      } else if (compacted && !initial) {
        await waitFor(() =>
          expect(result.current.data?.context_usage).toBeNull(),
        );
      }
      await act(async () => {
        pending.resolve(usage(144));
        await read;
        older.resolve(usage(110));
      });
      await waitFor(() =>
        expect(result.current.data?.total_tokens).toBe(refreshed ? 192 : 144),
      );
      expect(result.current.data?.context_usage?.percentage).toBe(
        refreshed ? 10 : compacted ? undefined : 25,
      );
      await act(async () => {
        await result.current.refetch();
      });
      await waitFor(() =>
        expect(result.current.data?.context_usage?.percentage).toBe(12),
      );
    },
  );
});

describe("InputBox send gating (runs:create)", () => {
  it("checks the template draft that was submitted even if the user edits it", async () => {
    mockCommandRequests();
    const warn = rs.spyOn(toast, "warning");
    const onSubmit = rs.fn();
    const { container } = renderComposer({ onSubmit, isWelcomeMode: true });

    fireEvent.click(await screen.findByRole("button", { name: "Research" }));
    fireEvent.click(getSubmitButton(container));
    typeText(container, "Research email etiquette");

    await waitFor(() =>
      expect(warn).toHaveBeenCalledWith(UNFINISHED_TEMPLATE_MESSAGE),
    );
    expect(onSubmit).not.toHaveBeenCalled();
    expect(container.querySelector("textarea")?.value).toBe(
      "Research email etiquette",
    );
  });

  it("cleans up sent attachments while keeping a newer identical template and its attachments", async () => {
    mockCommandRequests();
    rs.spyOn(URL, "createObjectURL").mockReturnValue("blob:notes");
    rs.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    const warn = rs.spyOn(toast, "warning");
    let finish!: () => void;
    const finished = new Promise<void>((resolve) => {
      finish = resolve;
    });
    const onSubmit = rs.fn<ComposerSubmit>(() => finished);
    const { container } = renderComposer({ onSubmit, isWelcomeMode: true });
    const text =
      "Conduct a deep dive research on [topic], and summarize the findings.";
    const fileInput = screen.getByLabelText("Upload files");
    const sentFile = new File(["First send"], "notes.txt");
    const nextFile = new File(["Newly attached notes"], "notes.txt");
    const attachmentButtons = () =>
      screen.getAllByRole("button", { name: "Remove attachment: notes.txt" });

    fireEvent.change(fileInput, { target: { files: [sentFile] } });
    submitForm(container, text);
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit.mock.calls[0]?.[0].files[0]?.file).toBe(sentFile);
    fireEvent.click(screen.getByRole("button", { name: "Research" }));
    fireEvent.change(fileInput, { target: { files: [nextFile] } });
    expect(attachmentButtons()).toHaveLength(2);

    await act(async () => finish());
    expect(container.querySelector("textarea")?.value).toBe(text);
    expect(attachmentButtons()).toHaveLength(1);
    fireEvent.click(getSubmitButton(container));
    await waitFor(() =>
      expect(warn).toHaveBeenCalledWith(UNFINISHED_TEMPLATE_MESSAGE),
    );
    expect(onSubmit).toHaveBeenCalledTimes(1);

    submitForm(container, "Research email etiquette");
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(2));
    const nextAttachments = onSubmit.mock.calls[1]?.[0].files;
    expect(nextAttachments).toHaveLength(1);
    expect(nextAttachments?.[0]?.file).toBe(nextFile);
  });

  it.each([false, true])(
    "rejects goal-set before thread preparation or goal writes (welcome=%s)",
    async (isWelcomeMode) => {
      const events: string[] = [];
      mockCommandRequests(events);
      const info = rs.spyOn(toast, "info");
      const success = rs.spyOn(toast, "success");
      const onSubmit = rs.fn();
      const onPrepareThread = rs.fn();
      const onGoalChange = rs.fn();
      const { container } = renderComposer({
        canCreateRuns: false,
        onSubmit,
        onPrepareThread,
        onGoalChange,
        isWelcomeMode,
      });

      submitForm(container, "/goal finish all tests");
      await waitFor(() =>
        expect(info).toHaveBeenCalledWith(
          expect.stringContaining("not permitted"),
        ),
      );

      expect(onPrepareThread).not.toHaveBeenCalled();
      expect(events).toEqual([]);
      expect(onSubmit).not.toHaveBeenCalled();
      expect(onGoalChange).not.toHaveBeenCalled();
      expect(success).not.toHaveBeenCalled();
      expect(container.querySelector("textarea")?.value).toBe(
        "/goal finish all tests",
      );
    },
  );

  it("preserves prepare, goal-save, and run-start ordering for an allowed role", async () => {
    const events: string[] = [];
    mockCommandRequests(events);
    const onSubmit = rs.fn(() => {
      events.push("submit");
    });
    const { container } = renderComposer({
      canCreateRuns: true,
      onSubmit,
      onPrepareThread: () => {
        events.push("prepare");
      },
    });

    submitForm(container, "/goal finish all tests");
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(events).toEqual(["prepare", "PUT", "submit"]);
  });

  it.each([
    ["/goal", "GET"],
    ["/goal clear", "DELETE"],
    ["/compact", "POST"],
  ])("allows %s without runs:create", async (command, method) => {
    const events: string[] = [];
    mockCommandRequests(events);
    const info = rs.spyOn(toast, "info");
    const onSubmit = rs.fn();
    const onPrepareThread = rs.fn();
    const { container } = renderComposer({
      canCreateRuns: false,
      onSubmit,
      onPrepareThread,
    });

    submitForm(container, command);
    await waitFor(() =>
      expect(container.querySelector("textarea")?.value).toBe(""),
    );
    expect(events).toEqual([method]);
    expect(onSubmit).not.toHaveBeenCalled();
    expect(onPrepareThread).not.toHaveBeenCalled();
    expect(info).not.toHaveBeenCalledWith(
      expect.stringContaining("not permitted"),
    );
  });

  it("disables the send affordance for a denied role and never fires onSubmit", () => {
    const onSubmit = rs.fn();
    const { container } = renderComposer({
      canCreateRuns: false,
      onSubmit,
    });

    const submit = getSubmitButton(container);
    expect(submit.disabled).toBe(true);

    fireEvent.click(submit);
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("blocks the Enter submit path for a denied role (handler-level gate)", async () => {
    const onSubmit = rs.fn();
    const { container } = renderComposer({
      canCreateRuns: false,
      onSubmit,
    });

    typeText(container, "hello");
    const form = container.querySelector("form");
    if (!(form instanceof HTMLFormElement)) {
      throw new Error("composer form not rendered");
    }
    fireEvent.submit(form);
    // PromptInput resolves the submit through a microtask chain (file
    // conversion promise) before calling onSubmit; flush it so an
    // ungated composer provably fires and this test is a real guard.
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("explains the permission boundary on the disabled affordance", () => {
    const { container } = renderComposer({
      canCreateRuns: false,
      onSubmit: rs.fn(),
    });

    const submit = getSubmitButton(container);
    expect(submit.getAttribute("aria-label")).toContain("not permitted");
    expect(submit.title).toContain("not permitted");
  });

  it("keeps send enabled for an unresolved permission list (default)", async () => {
    const onSubmit = rs.fn();
    const { container } = renderComposer({ onSubmit });

    const submit = getSubmitButton(container);
    expect(submit.disabled).toBe(false);

    typeText(container, "hello");
    const form = container.querySelector("form");
    if (!(form instanceof HTMLFormElement)) {
      throw new Error("composer form not rendered");
    }
    fireEvent.submit(form);
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
  });

  it.each([
    ["en-US", "Send"],
    ["zh-CN", "发送"],
  ] as const)("names the send action in %s", (locale, name) => {
    document.cookie = `locale=${locale}; path=/`;
    try {
      const { container } = renderComposer({ onSubmit: rs.fn(), locale });
      expect(screen.getByRole("button", { name })).toBe(
        getSubmitButton(container),
      );
    } finally {
      document.cookie = "locale=; max-age=0; path=/";
    }
  });
});

describe("InputBox /goal rejected by the server", () => {
  const BUSY = "A run is still going in this chat. Try again when it finishes.";
  const GOAL = {
    objective: "finish all tests",
    status: "active",
    created_at: "2026-10-07T00:00:00Z",
    updated_at: "2026-10-07T00:00:00Z",
    continuation_count: 0,
    max_continuations: 8,
    no_progress_count: 0,
    max_no_progress_continuations: 2,
  };

  function mockGoalResponses(
    respond: (method: string) => { status: number; body: unknown },
  ) {
    const methods: string[] = [];
    rs.stubGlobal(
      "fetch",
      rs.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url =
          typeof input === "string"
            ? input
            : input instanceof URL
              ? input.href
              : input.url;
        if (!url.endsWith("/goal")) {
          return new Response("{}", { status: 200 });
        }
        const method = init?.method ?? "GET";
        methods.push(method);
        const { status, body } = respond(method);
        return new Response(JSON.stringify(body), {
          status,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );
    return methods;
  }

  it.each([
    [
      "/goal finish all tests",
      "PUT",
      "Thread has a run in flight. Set the goal after the run finishes.",
    ],
    [
      "/goal clear",
      "DELETE",
      "Thread has a run in flight. Clear the goal after the run finishes.",
    ],
  ])(
    "keeps %s in the composer when %s returns 409",
    async (command, method, detail) => {
      const methods = mockGoalResponses(() => ({
        status: 409,
        body: { detail },
      }));
      const error = rs.spyOn(toast, "error");
      const success = rs.spyOn(toast, "success");
      const onSubmit = rs.fn();
      const onGoalChange = rs.fn();
      const { container } = renderComposer({ onSubmit, onGoalChange });

      submitForm(container, command);
      await waitFor(() => expect(error).toHaveBeenCalledWith(BUSY));
      // Let PromptInput settle the submit promise before reading the draft.
      await new Promise((resolve) => setTimeout(resolve, 50));

      expect(methods).toEqual([method]);
      expect(onSubmit).not.toHaveBeenCalled();
      expect(onGoalChange).not.toHaveBeenCalled();
      expect(success).not.toHaveBeenCalled();
      expect(container.querySelector("textarea")?.value).toBe(command);
    },
  );

  it("says a run is still going in zh-CN and keeps the draft", async () => {
    // useI18n re-reads the locale cookie on mount.
    document.cookie = "locale=zh-CN; path=/";
    try {
      mockGoalResponses(() => ({
        status: 409,
        body: { detail: "Thread has a run in flight." },
      }));
      const error = rs.spyOn(toast, "error");
      const { container } = renderComposer({
        onSubmit: rs.fn(),
        locale: "zh-CN",
      });

      submitForm(container, "/goal clear");
      await waitFor(() =>
        expect(error).toHaveBeenCalledWith(
          "这个对话还有运行未结束，结束后再试。",
        ),
      );
      await new Promise((resolve) => setTimeout(resolve, 50));
      expect(container.querySelector("textarea")?.value).toBe("/goal clear");
    } finally {
      document.cookie = "locale=; max-age=0; path=/";
    }
  });

  it("keeps the draft when a second submit replaces the first and then fails", async () => {
    let calls = 0;
    rs.stubGlobal(
      "fetch",
      rs.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url =
          typeof input === "string"
            ? input
            : input instanceof URL
              ? input.href
              : input.url;
        if (!url.endsWith("/goal")) {
          return new Response("{}", { status: 200 });
        }
        calls += 1;
        if (calls === 1) {
          // Pending until the second submit aborts it.
          return new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener("abort", () =>
              reject(new DOMException("aborted", "AbortError")),
            );
          });
        }
        await new Promise((resolve) => setTimeout(resolve, 50));
        return new Response(JSON.stringify({ detail: "busy" }), {
          status: 409,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );
    const error = rs.spyOn(toast, "error");
    const { container } = renderComposer({ onSubmit: rs.fn() });
    const draft = () => container.querySelector("textarea")?.value;

    submitForm(container, "/goal clear");
    await waitFor(() => expect(calls).toBe(1));
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() => expect(calls).toBe(2));
    // The stale first request leaves the composer to the second one.
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(draft()).toBe("/goal clear");

    await waitFor(() => expect(error).toHaveBeenCalledWith(BUSY));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(error).toHaveBeenCalledTimes(1);
    expect(draft()).toBe("/goal clear");
  });

  it("keeps the server's detail and the draft for other failures", async () => {
    mockGoalResponses(() => ({
      status: 422,
      body: { detail: "Goal objective is too long." },
    }));
    const error = rs.spyOn(toast, "error");
    const { container } = renderComposer({ onSubmit: rs.fn() });

    submitForm(container, "/goal finish all tests");
    await waitFor(() =>
      expect(error).toHaveBeenCalledWith("Goal objective is too long."),
    );
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(container.querySelector("textarea")?.value).toBe(
      "/goal finish all tests",
    );
  });

  it.each([
    [
      "a goal without a status",
      { objective: "finish" },
      null,
      "No active goal.",
    ],
    ["a paused goal", { ...GOAL, status: "paused" }, null, "No active goal."],
    [
      "an active goal without created_at",
      { objective: "finish", status: "active" },
      { objective: "finish", status: "active" },
      "Active goal: finish",
    ],
  ])(
    "reads %s like the backend's active-goal check",
    async (_name, stored, expected, message) => {
      mockGoalResponses(() => ({ status: 200, body: { goal: stored } }));
      const info = rs.spyOn(toast, "info");
      const onGoalChange = rs.fn();
      const { container } = renderComposer({ onSubmit: rs.fn(), onGoalChange });

      submitForm(container, "/goal");
      await waitFor(() => expect(onGoalChange).toHaveBeenCalledTimes(1));
      expect(onGoalChange).toHaveBeenCalledWith(expected, "status");
      expect(info).toHaveBeenCalledWith(message);
    },
  );

  it.each([
    ["/goal finish all tests", GOAL, "set"],
    ["/goal clear", null, "clear"],
    ["/goal", GOAL, "status"],
  ] as const)(
    "reports %s to the page as a %s change",
    async (command, goal, kind) => {
      mockGoalResponses(() => ({ status: 200, body: { goal } }));
      const onGoalChange = rs.fn();
      const { container } = renderComposer({ onSubmit: rs.fn(), onGoalChange });

      submitForm(container, command);
      await waitFor(() => expect(onGoalChange).toHaveBeenCalledTimes(1));
      expect(onGoalChange).toHaveBeenCalledWith(goal, kind);
      await waitFor(() =>
        expect(container.querySelector("textarea")?.value).toBe(""),
      );
    },
  );
});
