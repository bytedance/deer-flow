import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { useEffect, type ReactNode } from "react";

import { ThreadContext } from "@/components/workspace/messages/context";
import {
  SidecarProvider,
  useSidecar,
} from "@/components/workspace/sidecar/context";
import { SidecarPanel } from "@/components/workspace/sidecar/sidecar-panel";
import { AuthProvider } from "@/core/auth/AuthProvider";
import type { User } from "@/core/auth/types";
import { DEFAULT_LOCALE, type Locale } from "@/core/i18n";
import { I18nProvider } from "@/core/i18n/context";

// PromptInput clears the composer only when onSubmit resolves, so these tests
// drive the real panel and composer and control just the send outcome.

const mocks = rs.hoisted(() => ({
  createSidecarThread: rs.fn(),
  sendMessage: rs.fn(),
  toastError: rs.fn(),
  isResolvingRun: false,
  streamOptions: undefined as unknown,
  threadMetadata: {
    data: undefined as unknown,
    isLoading: false,
    isFetching: false,
  },
}));

rs.mock("next/navigation", () => ({
  useRouter: () => ({ push: rs.fn(), replace: rs.fn(), refresh: rs.fn() }),
  usePathname: () => "/workspace",
  useSearchParams: () => new URLSearchParams(),
}));

rs.mock("sonner", () => ({
  toast: Object.assign(rs.fn(), { error: mocks.toastError }),
}));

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

// The panel loads limits for the parent and then the newly created side chat.
rs.mock("@/core/uploads/api", () => ({
  getUploadLimits: async () => ({
    max_files: 5,
    max_file_size: 1024,
    max_total_size: 5120,
  }),
}));

rs.mock("@/core/sidecar/api", () => ({
  createSidecarThread: mocks.createSidecarThread,
  findLatestSidecarThread: async () => null,
}));

rs.mock("@/core/threads/hooks", () => ({
  useDeleteThread: () => ({ mutateAsync: rs.fn(), isPending: false }),
  useThreadMetadata: () => mocks.threadMetadata,
  useThreadStream: (options: unknown) => {
    mocks.streamOptions = options;
    return {
      thread: { isLoading: false, messages: [], values: {} },
      sendMessage: mocks.sendMessage,
      isResolvingRun: mocks.isResolvingRun,
      isUploading: false,
      isHistoryLoading: false,
      hasMoreHistory: false,
      loadMoreHistory: rs.fn(),
    };
  },
}));

const USER = {
  id: "user-1",
  email: "user@example.test",
  system_role: "user",
  needs_setup: false,
  oauth_provider: null,
} as User;

function Setup({ threadId }: { threadId: string | null }) {
  const sidecar = useSidecar();
  useEffect(() => {
    if (threadId) {
      sidecar.setSidecarThreadId(threadId);
    }
    sidecar.openContext({
      type: "referenced_message",
      label: "Earlier answer",
      role: "assistant",
      content: "Earlier answer",
    });
    // Run once: the setters are stable for the provider's lifetime.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return null;
}

function renderPanel(
  threadId: string | null,
  locale: Locale = DEFAULT_LOCALE,
): ReactNode {
  return (
    <I18nProvider initialLocale={locale}>
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <AuthProvider initialUser={USER}>
          <ThreadContext.Provider
            value={{ thread: { messages: [] } as never, isMock: false }}
          >
            <SidecarProvider
              parentThreadId="parent-1"
              isMock={false}
              context={{ thread_id: "parent-1" } as never}
            >
              <Setup threadId={threadId} />
              <SidecarPanel />
            </SidecarProvider>
          </ThreadContext.Provider>
        </AuthProvider>
      </QueryClientProvider>
    </I18nProvider>
  );
}

async function submitDraft(text: string) {
  const composer = await screen.findByRole<HTMLTextAreaElement>("textbox");
  await waitFor(() => expect(composer.disabled).toBe(false));
  fireEvent.change(composer, { target: { value: text } });
  await act(async () => {
    fireEvent.submit(composer.closest("form")!);
  });
  return composer;
}

async function settle() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
}

beforeEach(() => {
  mocks.createSidecarThread.mockReset();
  mocks.sendMessage.mockReset();
  mocks.toastError.mockReset();
  mocks.isResolvingRun = false;
  mocks.streamOptions = undefined;
  mocks.threadMetadata.data = undefined;
  mocks.threadMetadata.isLoading = false;
  mocks.threadMetadata.isFetching = false;
});

afterEach(() => {
  cleanup();
  document.cookie = "locale=; max-age=0; path=/";
});

it("gives the sidecar send button its Chinese accessible name", async () => {
  document.cookie = "locale=zh-CN; path=/";
  render(renderPanel("sidecar-1", "zh-CN"));

  const button = await screen.findByRole<HTMLButtonElement>("button", {
    name: "发送",
  });
  expect(button.type).toBe("submit");
});

it("keeps the side chat's runs out of the thread lists", async () => {
  render(renderPanel("sidecar-1"));

  await waitFor(() =>
    expect(mocks.streamOptions).toMatchObject({
      threadId: "sidecar-1",
      hiddenFromThreadLists: true,
    }),
  );
});

describe("SidecarPanel keeps the draft when a send fails", () => {
  it("forwards restored interrupts and initial metadata loading to the stream", async () => {
    const interrupts = { task: [{ value: { kind: "hitl_approval" } }] };
    mocks.threadMetadata.data = { interrupts };
    mocks.threadMetadata.isLoading = true;
    mocks.threadMetadata.isFetching = true;

    render(renderPanel("sidecar-1"));

    await waitFor(() =>
      expect(mocks.streamOptions).toMatchObject({
        threadId: "sidecar-1",
        restInterrupts: interrupts,
        restInterruptsLoading: true,
      }),
    );
  });

  it("does not treat a background metadata refetch as initial loading", async () => {
    mocks.threadMetadata.isFetching = true;

    render(renderPanel("sidecar-1"));

    await waitFor(() =>
      expect(mocks.streamOptions).toMatchObject({
        threadId: "sidecar-1",
        restInterruptsLoading: false,
      }),
    );
  });

  it("preserves the same draft while resolving a side chat run", async () => {
    const view = render(renderPanel("sidecar-1"));
    const composer = await screen.findByRole<HTMLTextAreaElement>("textbox");
    await waitFor(() => expect(composer.disabled).toBe(false));
    fireEvent.change(composer, { target: { value: "keep this question" } });
    mocks.isResolvingRun = true;
    view.rerender(renderPanel("sidecar-1"));
    expect(composer.disabled).toBe(true);
    await act(async () => {
      fireEvent.submit(composer.closest("form")!);
    });
    expect(mocks.sendMessage).not.toHaveBeenCalled();
    expect(composer.value).toBe("keep this question");
    mocks.isResolvingRun = false;
    view.rerender(renderPanel("sidecar-1"));
    expect(composer.disabled).toBe(false);
    // A conflict can also start after the button was pressed.
    mocks.sendMessage.mockResolvedValueOnce(undefined);
    await act(async () => {
      fireEvent.submit(composer.closest("form")!);
    });
    expect(mocks.sendMessage).toHaveBeenCalledTimes(1);
    expect(composer.value).toBe("keep this question");
    mocks.sendMessage.mockImplementationOnce(
      (_id, _message, _context, options: { onSent: () => void }) =>
        options.onSent(),
    );
    await act(async () => {
      fireEvent.submit(composer.closest("form")!);
    });
    expect(mocks.sendMessage).toHaveBeenCalledTimes(2);
    expect(mocks.sendMessage.mock.calls[0]?.[1]).toMatchObject({
      text: "keep this question",
    });
    await waitFor(() => expect(composer.value).toBe(""));
  });

  it("keeps the draft when creating the side chat fails", async () => {
    mocks.createSidecarThread.mockRejectedValue(new Error("create failed"));
    render(renderPanel(null));

    const composer = await submitDraft("my question");
    await waitFor(() =>
      expect(mocks.createSidecarThread).toHaveBeenCalledTimes(1),
    );
    await settle();

    expect(mocks.toastError).toHaveBeenCalledTimes(1);
    expect(mocks.toastError).toHaveBeenCalledWith("create failed");
    expect(mocks.sendMessage).not.toHaveBeenCalled();
    expect(composer.value).toBe("my question");
  });

  it("keeps the draft when sending to an existing side chat fails", async () => {
    mocks.sendMessage.mockRejectedValue(new Error("upload failed"));
    render(renderPanel("sidecar-1"));

    const composer = await submitDraft("my question");
    await waitFor(() => expect(mocks.sendMessage).toHaveBeenCalledTimes(1));
    await settle();

    expect(mocks.toastError).toHaveBeenCalledTimes(1);
    expect(mocks.toastError).toHaveBeenCalledWith("upload failed");
    expect(composer.value).toBe("my question");
  });

  it("keeps the draft when the first send after creating the side chat fails", async () => {
    mocks.createSidecarThread.mockResolvedValue({ thread_id: "sidecar-new" });
    mocks.sendMessage.mockRejectedValue(new Error("upload failed"));
    render(renderPanel(null));

    const composer = await submitDraft("my question");
    await waitFor(() => expect(mocks.sendMessage).toHaveBeenCalledTimes(1));
    expect(mocks.sendMessage.mock.calls[0]?.[0]).toBe("sidecar-new");
    await settle();

    expect(mocks.toastError).toHaveBeenCalledTimes(1);
    expect(mocks.toastError).toHaveBeenCalledWith("upload failed");
    expect(composer.value).toBe("my question");
  });

  it("clears the draft only after the first send to a new side chat finishes", async () => {
    let finishSend!: () => void;
    mocks.createSidecarThread.mockResolvedValue({ thread_id: "sidecar-new" });
    mocks.sendMessage.mockImplementation(
      (_id, _message, _context, options: { onSent: () => void }) =>
        new Promise<void>((resolve) => {
          options.onSent();
          finishSend = resolve;
        }),
    );
    render(renderPanel(null));

    const composer = await submitDraft("my question");
    await waitFor(() => expect(mocks.sendMessage).toHaveBeenCalledTimes(1));
    await settle();
    expect(composer.value).toBe("my question");

    await act(async () => finishSend());
    await waitFor(() => expect(composer.value).toBe(""));
    expect(mocks.toastError).not.toHaveBeenCalled();
  });
});
