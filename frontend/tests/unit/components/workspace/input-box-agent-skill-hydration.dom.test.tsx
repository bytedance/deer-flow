import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

import { PromptInputProvider } from "@/components/ai-elements/prompt-input";
import { InputBox } from "@/components/workspace/input-box";
import { ThreadContext } from "@/components/workspace/messages/context";
import { AuthProvider } from "@/core/auth/AuthProvider";
import { DEFAULT_LOCALE } from "@/core/i18n";
import { I18nProvider } from "@/core/i18n/context";
import { buildComposerDraftKey } from "@/core/threads/composer-draft";

const skillState = rs.hoisted(() => ({
  skills: [
    {
      name: "research",
      description: "Research a topic",
      category: "general",
      license: "MIT",
      enabled: true,
      editable: false,
    },
  ],
}));

rs.mock("next/navigation", () => ({
  useRouter: () => ({ push: rs.fn(), replace: rs.fn(), refresh: rs.fn() }),
  usePathname: () => "/workspace",
  useSearchParams: () => new URLSearchParams(),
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

rs.mock("@/core/skills/hooks", () => ({
  useSkills: () => ({
    skills: skillState.skills,
    isLoading: false,
    error: null,
  }),
}));

const draftKey = buildComposerDraftKey({
  userId: "user-1",
  agentName: "researcher",
  threadId: "thread-1",
});

type ComposerProps = {
  agentSkillsLoading: boolean;
  agentSkillNames?: string[] | null;
  threadId?: string;
};

function composer(
  { agentSkillsLoading, agentSkillNames, threadId = "thread-1" }: ComposerProps,
  queryClient: QueryClient,
) {
  return (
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
                threadId={threadId}
                draftAgentName="researcher"
                agentSkillNames={agentSkillNames}
                agentSkillsLoading={agentSkillsLoading}
                context={{ mode: "flash" } as never}
              />
            </PromptInputProvider>
          </ThreadContext.Provider>
        </AuthProvider>
      </QueryClientProvider>
    </I18nProvider>
  );
}

function renderComposer(initial: ComposerProps) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const view = render(composer(initial, queryClient));
  return {
    update: (props: ComposerProps) =>
      view.rerender(composer(props, queryClient)),
  };
}

afterEach(() => {
  rs.restoreAllMocks();
  window.sessionStorage.clear();
  cleanup();
});

describe("InputBox agent skill draft hydration", () => {
  it("waits for the agent scope before restoring a legacy selection as an inline reference", async () => {
    window.sessionStorage.setItem(
      draftKey,
      JSON.stringify({ version: 1, text: "topic", skillName: "research" }),
    );

    const view = renderComposer({
      agentSkillsLoading: true,
      agentSkillNames: undefined,
    });

    expect(screen.queryByRole("button", { name: "Remove skill" })).toBeNull();
    expect(window.sessionStorage.getItem(draftKey)).toContain(
      '"skillName":"research"',
    );

    view.update({ agentSkillNames: ["research"], agentSkillsLoading: false });

    await waitFor(() => {
      expect(screen.getByTestId("inline-skill-reference")).toBeTruthy();
    });
    expect(screen.getByRole("textbox").textContent).toBe("✦research topic");
  });

  it.each(["newly typed text", ""])(
    "keeps a newer edit (%j) when the agent scope finishes loading",
    (text) => {
      window.sessionStorage.setItem(
        draftKey,
        JSON.stringify({
          version: 1,
          text: "old ordinary draft",
          skillName: null,
        }),
      );
      const view = renderComposer({ agentSkillsLoading: true });
      const editor = screen.getByRole<HTMLTextAreaElement>("textbox");
      expect(editor.disabled).toBe(false);
      fireEvent.change(editor, { target: { value: "newly typed text" } });
      if (text === "") fireEvent.change(editor, { target: { value: "" } });
      expect(editor.value).toBe(text);

      view.update({ agentSkillNames: ["research"], agentSkillsLoading: false });

      expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe(text);
    },
  );

  it("restores the next thread's own draft after editing during loading", () => {
    const nextKey = buildComposerDraftKey({
      userId: "user-1",
      agentName: "researcher",
      threadId: "thread-2",
    });
    window.sessionStorage.setItem(
      nextKey,
      JSON.stringify({ version: 1, text: "next draft", skillName: null }),
    );
    const view = renderComposer({ agentSkillsLoading: true });
    fireEvent.change(screen.getByRole("textbox"), {
      target: { value: "first draft" },
    });

    view.update({ threadId: "thread-2", agentSkillsLoading: false });

    expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe(
      "next draft",
    );
    expect(window.sessionStorage.getItem(draftKey)).toContain("first draft");
  });

  it("preserves inherit semantics when an agent fetch fails", async () => {
    window.sessionStorage.setItem(
      draftKey,
      JSON.stringify({ version: 1, text: "topic", skillName: "research" }),
    );

    renderComposer({
      agentSkillsLoading: false,
      agentSkillNames: undefined,
    });

    await waitFor(() => {
      expect(screen.getByTestId("inline-skill-reference")).toBeTruthy();
    });
  });
});
