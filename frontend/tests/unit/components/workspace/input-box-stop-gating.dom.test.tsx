import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { toast } from "sonner";

import { PromptInputProvider } from "@/components/ai-elements/prompt-input";
import { InputBox } from "@/components/workspace/input-box";
import { ThreadContext } from "@/components/workspace/messages/context";
import { AuthProvider } from "@/core/auth/AuthProvider";
import { DEFAULT_LOCALE } from "@/core/i18n";
import { I18nProvider } from "@/core/i18n/context";
import {
  buildComposerDraftKey,
  writeComposerDraft,
} from "@/core/threads/composer-draft";

rs.mock("next/navigation", () => ({
  useRouter: () => ({ push: rs.fn(), replace: rs.fn(), refresh: rs.fn() }),
  usePathname: () => "/workspace",
  useSearchParams: () => new URLSearchParams(),
}));

// The composer's model selector is irrelevant to stop gating; keep the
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

rs.mock("@/core/skills/hooks", () => ({
  useSkills: () => ({
    skills: [],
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

function renderComposer({
  canStopStreaming,
  onStop,
  onBusySubmit,
  canCreateRuns,
}: {
  canStopStreaming?: boolean;
  onStop: () => void;
  onBusySubmit?: (
    text: string,
    mode: "queue" | "steer",
    files: File[],
  ) => Promise<unknown>;
  canCreateRuns?: boolean;
}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const tree = (onStopProp: () => void): ReactNode => (
    <I18nProvider initialLocale={DEFAULT_LOCALE}>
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
            value={{ thread: { messages: [] } as never, isMock: true }}
          >
            <PromptInputProvider>
              <InputBox
                threadId="thread-1"
                status="streaming"
                context={{ mode: "flash" } as never}
                onStop={onStopProp}
                canStopStreaming={canStopStreaming}
                canCreateRuns={canCreateRuns}
                onBusySubmit={onBusySubmit}
              />
            </PromptInputProvider>
          </ThreadContext.Provider>
        </AuthProvider>
      </QueryClientProvider>
    </I18nProvider>
  );
  return render(tree(onStop));
}

afterEach(() => {
  rs.restoreAllMocks();
  cleanup();
  window.sessionStorage.clear();
});

describe("InputBox stop gating (runs:cancel)", () => {
  it("blocks a saved unfinished template from being queued during a run", async () => {
    const text = "Research [topic]";
    writeComposerDraft(
      window.sessionStorage,
      buildComposerDraftKey({ userId: "user-1", threadId: "thread-1" }),
      {
        text,
        skillName: null,
        suggestionPlaceholder: { start: 9, end: 16, text: "[topic]" },
      },
    );
    const warn = rs.spyOn(toast, "warning");
    const onBusySubmit = rs.fn().mockResolvedValue({});
    renderComposer({ onStop: rs.fn(), onBusySubmit });
    const input = screen.getByRole<HTMLTextAreaElement>("textbox");
    const send = screen.getByRole("button", { name: "Send update" });
    await waitFor(() => expect(input.value).toBe(text));

    fireEvent.click(send);
    await waitFor(() =>
      expect(warn).toHaveBeenCalledWith(
        "Replace the suggestion placeholder before sending.",
      ),
    );
    expect(onBusySubmit).not.toHaveBeenCalled();
    expect(input.value).toBe(text);

    const manualText = "Keep [topic] as a literal field.";
    fireEvent.change(input, { target: { value: manualText } });
    fireEvent.click(send);
    await waitFor(() =>
      expect(onBusySubmit).toHaveBeenCalledWith(manualText, "queue", []),
    );
  });

  it("queues a file-only draft and keeps the file if the send fails", async () => {
    rs.spyOn(URL, "createObjectURL").mockReturnValue("blob:attachment");
    rs.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
    const onBusySubmit = rs
      .fn()
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce({});
    const { container } = renderComposer({ onStop: rs.fn(), onBusySubmit });
    const file = new File(["test"], "screenshot.png", { type: "image/png" });
    fireEvent.change(container.querySelector('input[type="file"]')!, {
      target: { files: [file] },
    });

    const send = screen.getByRole("button", { name: "Send update" });
    expect(send).toHaveProperty("disabled", false);
    fireEvent.click(send);
    await waitFor(() =>
      expect(onBusySubmit).toHaveBeenNthCalledWith(1, "", "queue", [file]),
    );
    await waitFor(() => expect(send).toHaveProperty("disabled", false));
    expect(
      screen.getByRole("button", { name: "Remove attachment: screenshot.png" }),
    ).toBeTruthy();

    fireEvent.click(send);
    await waitFor(() =>
      expect(onBusySubmit).toHaveBeenNthCalledWith(2, "", "queue", [file]),
    );
    await waitFor(() =>
      expect(
        screen.queryByRole("button", {
          name: "Remove attachment: screenshot.png",
        }),
      ).toBeNull(),
    );
  });

  it("keeps update sending separate from Stop and preserves a rejected draft", async () => {
    const onStop = rs.fn();
    const onBusySubmit = rs
      .fn()
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce({});
    renderComposer({ onStop, onBusySubmit });
    const input = screen.getByRole("textbox");
    fireEvent.change(input, { target: { value: "Include 2025" } });
    fireEvent.click(screen.getByRole("button", { name: "Send update" }));
    await waitFor(() =>
      expect(onBusySubmit).toHaveBeenCalledWith("Include 2025", "queue", []),
    );
    await waitFor(() =>
      expect(
        screen
          .getByRole("button", { name: "Send update" })
          .hasAttribute("disabled"),
      ).toBe(false),
    );
    expect((input as HTMLTextAreaElement).value).toBe("Include 2025");
    expect(onStop).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Send update" }));
    await waitFor(() => expect((input as HTMLTextAreaElement).value).toBe(""));
    fireEvent.click(screen.getByRole("button", { name: "Stop current task" }));
    expect(onStop).toHaveBeenCalledTimes(1);
  });

  it("does not expose input controls when creating Runs is denied", () => {
    renderComposer({
      onStop: rs.fn(),
      onBusySubmit: rs.fn(),
      canCreateRuns: false,
    });
    expect(
      screen.queryByRole("button", { name: "Send while working" }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "Send update" })).toBeNull();
  });
  it("disables the stop affordance for a denied role and never fires onStop", () => {
    const onStop = rs.fn();
    const { container } = renderComposer({ canStopStreaming: false, onStop });

    const submit = getSubmitButton(container);
    expect(submit.disabled).toBe(true);

    fireEvent.click(submit);
    expect(onStop).not.toHaveBeenCalled();
  });

  it("explains the permission boundary on the disabled affordance", () => {
    const { container } = renderComposer({
      canStopStreaming: false,
      onStop: rs.fn(),
    });

    const submit = getSubmitButton(container);
    expect(submit.getAttribute("aria-label")).toContain("not permitted");
    expect(submit.title).toContain("not permitted");
  });

  it("keeps stop enabled for an unresolved permission list (default)", () => {
    const onStop = rs.fn();
    renderComposer({ onStop });

    const stop = screen.getByRole<HTMLButtonElement>("button", {
      name: "Stop current task",
    });
    expect(stop.disabled).toBe(false);

    fireEvent.click(stop);
    expect(onStop).toHaveBeenCalledTimes(1);
  });
});
