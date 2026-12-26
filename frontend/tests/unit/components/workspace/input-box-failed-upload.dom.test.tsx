import { afterEach, beforeEach, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { useLayoutEffect, type PropsWithChildren } from "react";
import { toast } from "sonner";

import { PromptInputProvider } from "@/components/ai-elements/prompt-input";
import { InputBox } from "@/components/workspace/input-box";
import { ThreadContext } from "@/components/workspace/messages/context";
import { AuthProvider } from "@/core/auth/AuthProvider";
import { DEFAULT_LOCALE } from "@/core/i18n";
import { I18nProvider } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { MODELS_QUERY_KEY } from "@/core/models/hooks";
import type { Model } from "@/core/models/types";
import { stageProjectAttachment } from "@/core/projects/composer-attach";
import type { AttachProjectDocumentResult } from "@/core/projects/types";
import { useThreadSettings } from "@/core/settings/hooks";
import {
  activatePreferences,
  getBaseSettingsSnapshot,
  resolveThreadContext,
} from "@/core/settings/store";
import {
  buildComposerDraftKey,
  readComposerDraft,
} from "@/core/threads/composer-draft";
import { useThreadStream } from "@/core/threads/hooks";
import type { UploadResponse } from "@/core/uploads/api";

// Exercise the composer and the real sendMessage together up to the SDK boundary.

const mocks = rs.hoisted(() => ({ submit: rs.fn(async () => undefined) }));

rs.mock("next/navigation", () => ({
  useRouter: () => ({ push: rs.fn(), replace: rs.fn(), refresh: rs.fn() }),
  usePathname: () => "/workspace",
  useSearchParams: () => new URLSearchParams(),
}));

rs.mock("@langchain/langgraph-sdk/react", () => ({
  useStream: () => ({
    isLoading: false,
    messages: [],
    stop: rs.fn(async () => undefined),
    submit: mocks.submit,
    values: { artifacts: [], messages: [], title: "", todos: [] },
  }),
}));

const ATTACHMENT: AttachProjectDocumentResult = {
  filename: "roadmap.md",
  size_bytes: 2048,
  virtual_path: "/mnt/user-data/uploads/roadmap.md",
  artifact_url:
    "/api/threads/thread-1/artifacts/mnt/user-data/uploads/roadmap.md",
};

const UPLOAD_RESPONSE: UploadResponse = {
  success: true,
  files: [
    {
      filename: "notes.txt",
      size: 5,
      path: "/data/uploads/notes.txt",
      virtual_path: "/mnt/user-data/uploads/notes.txt",
      artifact_url: "/api/threads/thread-1/artifacts/notes.txt",
    },
  ],
  message: "ok",
  skipped_files: [],
};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function ChatComposer(agent: {
  draftAgentName?: string;
  agentSkillsLoading?: boolean;
}) {
  const [settings] = useThreadSettings("thread-1");
  const { sendMessage, isUploading } = useThreadStream({
    context: settings.context,
    isMock: false,
    threadId: "thread-1",
  });
  return (
    <InputBox
      threadId="thread-1"
      status="ready"
      disabled={isUploading}
      context={settings.context}
      {...agent}
      onContextChange={(context) => resolveThreadContext("thread-1", context)}
      onSubmit={(message, options) =>
        sendMessage("thread-1", message, undefined, options)
      }
    />
  );
}

function renderChat(composer = <ChatComposer />, models: Model[] = []) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(MODELS_QUERY_KEY, {
    models,
    token_usage: { enabled: false },
  });
  const wrapper = ({ children }: PropsWithChildren) => (
    <I18nProvider initialLocale={DEFAULT_LOCALE}>
      <QueryClientProvider client={client}>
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
            value={{ thread: { messages: [] } as never, isMock: false }}
          >
            <PromptInputProvider>{children}</PromptInputProvider>
          </ThreadContext.Provider>
        </AuthProvider>
      </QueryClientProvider>
    </I18nProvider>
  );
  return render(composer, { wrapper });
}

let uploadAttempts = 0;
let firstUploadResponse: () => Response;

beforeEach(() => {
  uploadAttempts = 0;
  firstUploadResponse = () => json({ detail: "disk full" }, 500);
  mocks.submit.mockClear();
  // happy-dom's File is not a Node Blob, so the composer's preview URL needs
  // a stand-in.
  rs.spyOn(URL, "createObjectURL").mockReturnValue("blob:attachment");
  rs.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
  rs.stubGlobal("fetch", async (input: unknown) => {
    const url = String(input);
    if (/\/api\/threads\/[^/]+\/uploads$/.test(url)) {
      uploadAttempts += 1;
      return uploadAttempts === 1
        ? firstUploadResponse()
        : json(UPLOAD_RESPONSE);
    }
    if (url.endsWith("/api/skills")) return json({ skills: [] });
    if (/\/runs(\?|$)/.test(url)) {
      return json([]);
    }
    return json({ data: [], has_more: false, next_before_seq: null });
  });
});

afterEach(() => {
  cleanup();
  rs.restoreAllMocks();
  rs.unstubAllGlobals();
  window.sessionStorage.clear();
});

it("sends the resolved model and mode when Enter precedes the agent selection effect", async () => {
  const preferences = activatePreferences(
    { mode: "ultra", reasoning_effort: "medium" },
    rs.fn(),
  );
  resolveThreadContext("thread-1", {
    model_name: "limited",
    mode: "flash",
    reasoning_effort: undefined,
  });

  function AgentChat({ loading }: { loading: boolean }) {
    // The first enabled render has committed, but the passive effect has
    // not yet replaced the previous chat's Flash context.
    useLayoutEffect(() => {
      if (loading) return;
      expect(getBaseSettingsSnapshot().context.mode).toBe("flash");
      screen.getByRole("textbox").dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Enter",
          code: "Enter",
          bubbles: true,
          cancelable: true,
        }),
      );
    }, [loading]);
    return (
      <ChatComposer draftAgentName="researcher" agentSkillsLoading={loading} />
    );
  }

  try {
    const { rerender } = renderChat(<AgentChat loading />, [
      {
        id: "capable",
        name: "capable",
        model: "capable",
        display_name: "Capable",
        supports_thinking: true,
        supports_reasoning_effort: true,
      },
    ]);
    fireEvent.change(screen.getByRole("textbox"), {
      target: { value: "Plan my trip" },
    });
    rerender(<AgentChat loading={false} />);

    await waitFor(() => expect(mocks.submit).toHaveBeenCalledTimes(1));
    expect(mocks.submit).toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({
        context: expect.objectContaining({
          model_name: "capable",
          mode: "ultra",
          reasoning_effort: "medium",
          mode_default_fields: ["thinking_enabled", "reasoning_effort"],
          thinking_enabled: true,
          is_plan_mode: true,
          subagent_enabled: true,
        }),
      }),
    );
  } finally {
    cleanup();
    preferences.stop();
  }
});

async function expectUploadRetryPreservesDraftAndAttachments() {
  stageProjectAttachment("thread-1", ATTACHMENT);
  const { container } = renderChat();
  await screen.findByTestId("project-attachment-chip");
  fireEvent.change(screen.getByRole("textbox"), {
    target: { value: "summarize it" },
  });
  fireEvent.change(document.querySelector('input[type="file"]')!, {
    target: {
      files: [new File(["notes"], "notes.txt", { type: "text/plain" })],
    },
  });
  await screen.findByTitle("notes.txt");

  fireEvent.submit(container.querySelector("form")!);
  await waitFor(() => expect(uploadAttempts).toBe(1));
  await waitFor(() =>
    expect(screen.getByRole<HTMLTextAreaElement>("textbox").disabled).toBe(
      false,
    ),
  );

  expect(mocks.submit).not.toHaveBeenCalled();
  expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe(
    "summarize it",
  );
  expect(screen.getByTitle("notes.txt")).toBeTruthy();
  expect(screen.getByTestId("project-attachment-chip")).toBeTruthy();

  fireEvent.submit(container.querySelector("form")!);
  await waitFor(() => expect(mocks.submit).toHaveBeenCalledTimes(1));
  const [input] = mocks.submit.mock.calls[0] as unknown as [
    {
      messages: Array<{
        content: unknown;
        additional_kwargs?: { files?: Array<{ path?: string }> };
      }>;
    },
  ];
  const sent = input.messages.at(-1);
  expect(sent?.additional_kwargs?.files?.map((file) => file.path)).toEqual([
    ATTACHMENT.virtual_path,
    "/mnt/user-data/uploads/notes.txt",
  ]);
}

it.each(["HTTP error", "unsuccessful HTTP 200"])(
  "retries an upload after %s with the draft and staged project attachment still attached",
  async (failure) => {
    if (failure === "unsuccessful HTTP 200") {
      firstUploadResponse = () =>
        json({
          success: false,
          files: [],
          message: "Successfully uploaded 0 file(s); skipped 1 unsafe file(s)",
          skipped_files: ["notes.txt"],
        });
    }
    await expectUploadRetryPreservesDraftAndAttachments();
  },
);

it("retries a failed file independently, retains successful files and only sends after explicit submit", async () => {
  const baseFetch = globalThis.fetch;
  const attempts: string[] = [];
  rs.stubGlobal("fetch", async (input: unknown, init?: RequestInit) => {
    if (!String(input).endsWith("/uploads"))
      return baseFetch(input as RequestInfo, init);
    const file = (init!.body as FormData).get("files") as File;
    attempts.push(file.name);
    if (
      file.name === "retry.txt" &&
      attempts.filter((name) => name === file.name).length === 1
    )
      return json({}, 500);
    return json({
      ...UPLOAD_RESPONSE,
      files: [
        {
          ...UPLOAD_RESPONSE.files[0],
          filename: file.name,
          virtual_path: `/mnt/user-data/uploads/${file.name}`,
        },
      ],
    });
  });
  const { container } = renderChat();
  fireEvent.change(screen.getByRole("textbox"), {
    target: { value: "review both" },
  });
  fireEvent.change(document.querySelector('input[type="file"]')!, {
    target: {
      files: [new File(["a"], "success.txt"), new File(["b"], "retry.txt")],
    },
  });
  await screen.findByTitle("retry.txt");
  fireEvent.submit(container.querySelector("form")!);
  const retry = await screen.findByRole("button", {
    name: "Retry upload: retry.txt",
  });
  expect(mocks.submit).not.toHaveBeenCalled();
  fireEvent.click(retry);
  await waitFor(() =>
    expect(
      screen.queryByRole("button", { name: "Retry upload: retry.txt" }),
    ).toBeNull(),
  );
  expect(mocks.submit).not.toHaveBeenCalled();
  fireEvent.submit(container.querySelector("form")!);
  await waitFor(() => expect(mocks.submit).toHaveBeenCalledTimes(1));
  expect(attempts).toEqual(["success.txt", "retry.txt", "retry.txt"]);
});

it("cancels a single upload without submitting or losing the draft", async () => {
  const baseFetch = globalThis.fetch;
  let uploadSignal: AbortSignal | undefined;
  rs.stubGlobal("fetch", async (input: unknown, init?: RequestInit) => {
    if (!String(input).endsWith("/uploads"))
      return baseFetch(input as RequestInfo, init);
    uploadSignal = init!.signal!;
    return new Promise<Response>((_, reject) =>
      uploadSignal!.addEventListener(
        "abort",
        () => reject(new DOMException("Aborted", "AbortError")),
        { once: true },
      ),
    );
  });
  const { container } = renderChat();
  fireEvent.change(screen.getByRole("textbox"), {
    target: { value: "keep this draft" },
  });
  fireEvent.change(document.querySelector('input[type="file"]')!, {
    target: { files: [new File(["a"], "cancel.txt")] },
  });
  await screen.findByTitle("cancel.txt");
  fireEvent.submit(container.querySelector("form")!);
  await waitFor(() => expect(uploadSignal).toBeTruthy());
  fireEvent.click(
    await screen.findByRole("button", { name: "Cancel upload: cancel.txt" }),
  );
  await screen.findByRole("button", { name: "Retry upload: cancel.txt" });
  expect(uploadSignal!.aborted).toBe(true);
  expect(mocks.submit).not.toHaveBeenCalled();
  expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe(
    "keep this draft",
  );
});

it("keeps the draft through a failed upload and a busy /goal, then runs the goal's objective once", async () => {
  // A /goal the Gateway refuses with 409 never reaches sendMessage, so like
  // a failed upload it must leave the composer and its stored draft alone.
  const goalStatuses: number[] = [];
  const baseFetch = globalThis.fetch;
  rs.stubGlobal("fetch", async (input: unknown, init?: RequestInit) => {
    if (String(input).endsWith("/api/threads/thread-1/goal")) {
      const status = goalStatuses.length === 0 ? 409 : 200;
      goalStatuses.push(status);
      return status === 409
        ? json({ detail: "Thread has a run in flight." }, 409)
        : json({ goal: { objective: "finish all tests", status: "active" } });
    }
    return baseFetch(input as RequestInfo, init);
  });
  const error = rs.spyOn(toast, "error");
  const draftKey = buildComposerDraftKey({
    userId: "user-1",
    threadId: "thread-1",
  });
  const storedDraft = () =>
    readComposerDraft(window.sessionStorage, draftKey)?.text;
  const textbox = () => screen.getByRole<HTMLTextAreaElement>("textbox");
  const { container } = renderChat();
  const submit = () => fireEvent.submit(container.querySelector("form")!);

  fireEvent.change(textbox(), { target: { value: "summarize it" } });
  fireEvent.change(document.querySelector('input[type="file"]')!, {
    target: {
      files: [new File(["notes"], "notes.txt", { type: "text/plain" })],
    },
  });
  await screen.findByTitle("notes.txt");
  await waitFor(() => expect(storedDraft()).toBe("summarize it"));
  submit();
  await waitFor(() => expect(uploadAttempts).toBe(1));
  await waitFor(() => expect(textbox().disabled).toBe(false));
  expect(textbox().value).toBe("summarize it");
  expect(storedDraft()).toBe("summarize it");

  fireEvent.click(
    screen.getByRole("button", { name: "Remove attachment: notes.txt" }),
  );
  fireEvent.change(textbox(), {
    target: { value: "/goal finish all tests" },
  });
  await waitFor(() => expect(storedDraft()).toBe("/goal finish all tests"));
  submit();
  await waitFor(() =>
    expect(error).toHaveBeenCalledWith(enUS.inputBox.goalBar.busy),
  );
  // Let PromptInput settle the rejected submit before reading the composer.
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(textbox().value).toBe("/goal finish all tests");
  expect(storedDraft()).toBe("/goal finish all tests");
  expect(mocks.submit).not.toHaveBeenCalled();

  submit();
  await waitFor(() => expect(mocks.submit).toHaveBeenCalledTimes(1));
  expect(goalStatuses).toEqual([409, 200]);
  expect(uploadAttempts).toBe(1);
  const [input] = mocks.submit.mock.calls[0] as unknown as [
    {
      messages: Array<{
        content: unknown;
        additional_kwargs?: { files?: unknown };
      }>;
    },
  ];
  const sent = input.messages.at(-1);
  expect(JSON.stringify(sent?.content)).toContain("finish all tests");
  expect(JSON.stringify(sent?.content)).not.toContain("/goal");
  expect(sent?.additional_kwargs?.files).toBeUndefined();
  await waitFor(() => expect(textbox().value).toBe(""));
  // Past the draft-save delay: nothing writes the sent text back.
  await new Promise((resolve) => setTimeout(resolve, 400));
  expect(storedDraft()).toBeUndefined();
});
