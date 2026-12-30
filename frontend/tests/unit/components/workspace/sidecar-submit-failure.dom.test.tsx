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
import { StrictMode, useEffect, useLayoutEffect, type ReactNode } from "react";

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
  findLatestSidecarThread: rs.fn(),
  sendMessage: rs.fn(),
  toastError: rs.fn(),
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

rs.mock("@/core/sidecar/api", () => ({
  createSidecarThread: mocks.createSidecarThread,
  findLatestSidecarThread: mocks.findLatestSidecarThread,
}));

rs.mock("@/core/threads/hooks", () => ({
  useDeleteThread: () => ({ mutateAsync: rs.fn(), isPending: false }),
  useThreadMetadata: () => mocks.threadMetadata,
  useThreadStream: (options: unknown) => {
    mocks.streamOptions = options;
    return {
      thread: { isLoading: false, messages: [], values: {} },
      sendMessage: mocks.sendMessage,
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
  parentThreadId = "parent-1",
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
              parentThreadId={parentThreadId}
              isMock={false}
              context={{ thread_id: parentThreadId } as never}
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
  mocks.findLatestSidecarThread.mockReset();
  mocks.findLatestSidecarThread.mockResolvedValue(null);
  mocks.sendMessage.mockReset();
  mocks.toastError.mockReset();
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
      () =>
        new Promise<void>((resolve) => {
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

describe("Leaving the parent chat during the side chat lookup", () => {
  it("aborts the lookup", () => {
    mocks.findLatestSidecarThread.mockReturnValue(new Promise(() => undefined));
    const aborted = () =>
      mocks.findLatestSidecarThread.mock.calls.map(
        ([lookup]) => lookup.signal?.aborted,
      );
    const abortedInCommit: unknown[] = [];
    function NextChat() {
      useLayoutEffect(() => {
        abortedInCommit.push(aborted());
      }, []);
      return null;
    }
    const provider = (parentThreadId: string, children: ReactNode) => (
      <StrictMode>
        <SidecarProvider
          parentThreadId={parentThreadId}
          context={{ thread_id: parentThreadId } as never}
        >
          {children}
        </SidecarProvider>
      </StrictMode>
    );

    // Strict Mode mounts twice, and the second mount looks up again.
    const { rerender, unmount } = render(provider("parent-1", null));
    expect(aborted()).toEqual([true, false]);
    rerender(provider("parent-2", <NextChat />));
    expect(abortedInCommit[0]).toEqual([true, true]);
    expect(aborted()).toEqual([true, true, false]);
    unmount();
    expect(aborted()).toEqual([true, true, true]);
  });

  it.each([
    ["the page closes", "fails"],
    ["the page closes", "finds nothing"],
    ["another chat opens", "fails"],
    ["another chat opens", "finds nothing"],
  ])(
    "creates no side chat when %s and the lookup %s",
    async (leaving, outcome) => {
      let settleLookup!: () => void;
      mocks.findLatestSidecarThread.mockImplementationOnce(
        () =>
          new Promise((resolve, reject) => {
            settleLookup = () =>
              outcome === "fails"
                ? reject(new Error("AbortError"))
                : resolve(null);
          }),
      );
      const { rerender, unmount } = render(renderPanel(null));
      const composer = await submitDraft("my question");

      if (leaving === "the page closes") unmount();
      else rerender(renderPanel(null, DEFAULT_LOCALE, "parent-2"));
      settleLookup();
      await settle();

      expect(mocks.createSidecarThread).not.toHaveBeenCalled();
      expect(mocks.sendMessage).not.toHaveBeenCalled();
      expect(mocks.toastError).not.toHaveBeenCalled();
      expect(composer.value).toBe("my question");
    },
  );
});
