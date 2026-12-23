import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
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
import type { ComponentProps, ReactNode } from "react";
import { toast } from "sonner";

import { PromptInputProvider } from "@/components/ai-elements/prompt-input";
import {
  useWorkerPanel,
  WorkerPanelProvider,
} from "@/components/workspace/coordination/context";
import { InputBox } from "@/components/workspace/input-box";
import {
  focusReferenceAt,
  readReferenceEditor,
  referenceCaret,
  referenceToken,
} from "@/components/workspace/mentions/inline-references";
import { ThreadContext } from "@/components/workspace/messages/context";
import { AuthProvider } from "@/core/auth/AuthProvider";
import { type TaskSummary } from "@/core/coordination/types";
import { DEFAULT_LOCALE } from "@/core/i18n";
import { I18nProvider } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import {
  buildComposerDraftKey,
  readComposerDraft,
  writeComposerDraft,
} from "@/core/threads/composer-draft";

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

const pluginSearch = rs.fn();
rs.mock("@/core/extensions/hooks", () => ({
  useFrontendExtensions: () => ({
    data: pluginEntries,
    isPending: false,
    isError: false,
  }),
}));
const pluginEntries = [
  {
    namespace: "community.team",
    viewer_id: "user-1",
    module: "team",
    entry: null,
    title: "Team",
    description: "",
    settings: { enabled: true },
    extension: {
      apiVersion: 1,
      module: "team",
      mentionProviders: [
        { id: "people", label: "People", search: pluginSearch },
      ],
    },
  },
];

const skillCatalog = [
  {
    name: "research",
    description: "Research a topic",
    category: "general",
    license: "MIT",
    enabled: true,
    editable: false,
  },
];
const skillsQuery = {
  isLoading: false,
  error: null as Error | null,
  refetch: rs.fn(),
};
rs.mock("@/core/skills/hooks", () => ({
  useSkills: () => ({
    skills: skillCatalog,
    ...skillsQuery,
  }),
}));

// Each test gets its own thread id: the composer persists the selected skill in
// a debounced, thread-scoped draft, and a shared id would let the first test's
// selection land in the second test's storage key.
function renderComposer(
  threadId = "mentions-thread",
  onSubmit = rs.fn(),
  onPrepareThread = rs.fn(),
  props: Partial<ComponentProps<typeof InputBox>> = {},
  isMock = true,
  workers?: readonly TaskSummary[],
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const composer = (currentThreadId: string) => (
    <PromptInputProvider>
      <InputBox
        threadId={currentThreadId}
        projectId="project-1"
        onSubmit={onSubmit}
        onPrepareThread={onPrepareThread}
        status="ready"
        context={{ mode: "flash" } as never}
        {...props}
      />
    </PromptInputProvider>
  );
  const tree = (
    currentThreadId: string,
    allowWorkerReferences = true,
  ): ReactNode => (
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
            value={{ thread: { messages: [] } as never, isMock }}
          >
            {workers ? (
              <WorkerPanelProvider
                tasks={workers}
                onOpen={() => undefined}
                allowWorkerReferences={allowWorkerReferences}
              >
                <WorkerTargetStatus />
                {composer(currentThreadId)}
              </WorkerPanelProvider>
            ) : (
              composer(currentThreadId)
            )}
          </ThreadContext.Provider>
        </AuthProvider>
      </QueryClientProvider>
    </I18nProvider>
  );
  const rendered = render(tree(threadId));
  return {
    ...rendered,
    rerenderThread: (
      currentThreadId: string,
      allowWorkerReferences?: boolean,
    ) => rendered.rerender(tree(currentThreadId, allowWorkerReferences)),
  };
}

const attach = rs.fn();
const capability = {
  enabled: true,
  maxReferences: 3,
  isLoading: false,
  isSuccess: true,
  error: null as Error | null,
  refetch: rs.fn(),
};
const polish = rs.fn();
rs.mock("@/core/input-polish/api", () => ({
  polishInputDraft: (...args: unknown[]) => polish(...args),
}));
rs.mock("@/core/features/hooks", () => ({
  useConversationReferencesCapability: () => capability,
}));
rs.mock("@/core/projects/api", () => ({
  attachProjectDocument: (...args: unknown[]) => attach(...args),
}));
rs.mock("@/core/projects/hooks", () => ({
  useInfiniteProjectDocuments: () => ({
    data: {
      pages: [
        {
          documents: [
            {
              id: "doc-1",
              name: "report.pdf",
              size_bytes: 10,
              content_missing: false,
            },
          ],
        },
      ],
    },
    isPending: false,
  }),
}));
rs.mock("@/core/threads/hooks", () => ({
  useInfiniteThreads: () => ({
    data: {
      pages: [
        [
          {
            thread_id: "source-1",
            values: { title: "Writer brief" },
            metadata: { agent_name: "writer" },
          },
          ...[2, 3, 4].map((id) => ({
            thread_id: `source-${id}`,
            values: { title: `Brief ${id}` },
            metadata: {},
          })),
        ],
      ],
    },
    isPending: false,
  }),
}));

beforeEach(() => {
  pluginSearch.mockReset();
  pluginSearch.mockResolvedValue([]);
  skillCatalog.splice(1);
  capability.enabled = true;
  capability.maxReferences = 3;
  capability.isLoading = false;
  capability.isSuccess = true;
  capability.error = null;
  capability.refetch.mockReset();
  polish.mockReset();
  skillsQuery.isLoading = false;
  skillsQuery.error = null;
  skillsQuery.refetch.mockReset();
  attach.mockReset();
  attach.mockResolvedValue({
    filename: "report.pdf",
    size_bytes: 10,
    virtual_path: "/mnt/user-data/uploads/report.pdf",
    artifact_url: "/artifact",
  });
});
afterEach(() => {
  cleanup();
  window.sessionStorage.clear();
  rs.restoreAllMocks();
});
function enterMention(
  container: HTMLElement,
  text: string,
  caret = text.length,
) {
  const input = container.querySelector("textarea");
  if (!input) {
    const editor = container.querySelector<HTMLElement>(
      '[contenteditable="true"]',
    )!;
    const node = document.createTextNode(" " + text);
    editor.append(node);
    const range = document.createRange();
    range.setStart(node, 1 + caret);
    range.collapse(true);
    window.getSelection()?.removeAllRanges();
    window.getSelection()?.addRange(range);
    fireEvent.input(editor);
    return editor as HTMLTextAreaElement;
  }
  fireEvent.focus(input);
  fireEvent.change(input, {
    target: { value: text, selectionStart: caret, selectionEnd: caret },
  });
  return input;
}

function holdAnimationFrames() {
  let nextId = 0;
  const pending = new Map<number, FrameRequestCallback>();
  rs.spyOn(globalThis, "requestAnimationFrame").mockImplementation(
    (callback) => {
      const id = ++nextId;
      pending.set(id, callback);
      return id;
    },
  );
  rs.spyOn(globalThis, "cancelAnimationFrame").mockImplementation((id) => {
    pending.delete(id);
  });
  return {
    flush() {
      const callbacks = [...pending.values()];
      pending.clear();
      for (const callback of callbacks) callback(performance.now());
    },
  };
}

describe("mention selection focus", () => {
  it("focuses the replacement editor at the canonical insertion caret before the next animation frame", () => {
    const { container } = renderComposer("mention-focus-before-frame");
    const input = enterMention(container, "Use @res carefully", 8);
    act(() => input.focus());
    holdAnimationFrames();

    fireEvent.keyDown(input, { key: "Enter" });

    const editor = container.querySelector<HTMLElement>(
      '[contenteditable="true"]',
    )!;
    const token = referenceToken("skill", "research", "research");
    expect({
      focused: document.activeElement === editor,
      caret: referenceCaret(editor),
      text: readReferenceEditor(editor),
    }).toEqual({
      focused: true,
      caret: "Use ".length + token.length + 1,
      text: `Use ${token}  carefully`,
    });
  });

  it("does not overwrite a user's subsequent caret move with a late mention callback", () => {
    const { container } = renderComposer("mention-late-frame-caret");
    const input = enterMention(container, "Use @res carefully", 8);
    act(() => input.focus());
    const frames = holdAnimationFrames();
    fireEvent.keyDown(input, { key: "Enter" });

    const editor = container.querySelector<HTMLElement>(
      '[contenteditable="true"]',
    )!;
    act(() => focusReferenceAt(editor, 1));
    fireEvent.keyUp(editor, { key: "ArrowLeft" });
    expect(referenceCaret(editor)).toBe(1);

    act(() => frames.flush());

    expect(document.activeElement).toBe(editor);
    expect(referenceCaret(editor)).toBe(1);
  });

  it("keeps focus and the canonical caret when the last selected reference is toggled off", () => {
    const token = referenceToken("skill", "research", "research");
    saveDraft("last-reference-focus", `Start ${token} end`);
    const { container } = renderComposer("last-reference-focus");
    const editor = container.querySelector<HTMLElement>(
      '[contenteditable="true"]',
    )!;
    act(() => focusReferenceAt(editor, 2));
    const picker = screen.getByTestId("mention-button");
    act(() => picker.focus());
    holdAnimationFrames();
    fireEvent.click(picker);
    fireEvent.click(
      screen.getByRole("option", { name: "research Research a topic" }),
    );

    // The composer intentionally retains its inline editor after the last
    // reference; no textarea remount is required to preserve native undo.
    expect(screen.queryByTestId("inline-skill-reference")).toBeNull();
    expect(container.querySelector('[contenteditable="true"]')).toBe(editor);
    expect({
      focused: document.activeElement === editor,
      caret: referenceCaret(editor),
      text: readReferenceEditor(editor),
    }).toEqual({ focused: true, caret: 2, text: "Start  end" });
  });
});

describe("unified composer mentions", () => {
  it("submits a plugin selection as readable text and structured metadata", async () => {
    pluginSearch.mockResolvedValue([{ id: "alice", label: "Alice" }]);
    const submit = rs.fn();
    const { container } = renderComposer("plugin-mention", submit);
    enterMention(container, "Ask @ali");
    fireEvent.click(
      await screen.findByRole("option", { name: "Alice People" }),
    );
    expect(screen.getByTestId("extension-mention-chip")).toBeTruthy();
    fireEvent.keyDown(container.querySelector('[contenteditable="true"]')!, {
      key: "Enter",
    });
    await waitFor(() => expect(submit).toHaveBeenCalled());
    expect(submit.mock.calls[0]![0].text).toBe("Ask @Alice ");
    expect(
      submit.mock.calls[0]![1].additionalKwargs.extension_mentions,
    ).toEqual([
      {
        namespace: "community.team",
        provider: "people",
        id: "alice",
        label: "Alice",
      },
    ]);
  });
  it("drops metadata when a plugin reference is toggled off", async () => {
    pluginSearch.mockResolvedValue([{ id: "alice", label: "Alice" }]);
    const submit = rs.fn();
    const { container } = renderComposer("remove-plugin-mention", submit);
    enterMention(container, "Ask @ali");
    fireEvent.click(
      await screen.findByRole("option", { name: "Alice People" }),
    );
    enterMention(container, "@ali");
    fireEvent.click(
      await screen.findByRole("option", { name: "Alice People" }),
    );
    expect(screen.queryByTestId("extension-mention-chip")).toBeNull();
    fireEvent.keyDown(container.querySelector('[contenteditable="true"]')!, {
      key: "Enter",
    });
    await waitFor(() => expect(submit).toHaveBeenCalled());
    expect(
      submit.mock.calls[0]![1].additionalKwargs?.extension_mentions,
    ).toBeUndefined();
  });
  it("clears cached conversation metadata when the draft owner changes", async () => {
    const submit = rs.fn();
    const rendered = renderComposer("cache-first", submit);
    enterMention(rendered.container, "@Writer");
    fireEvent.click(screen.getByRole("option", { name: "Writer brief" }));
    await waitFor(() =>
      expect(screen.getByTestId("conversation-reference-chip")).toBeTruthy(),
    );
    rendered.rerenderThread("cache-next");
    await waitFor(() =>
      expect(screen.queryByTestId("conversation-reference-chip")).toBeNull(),
    );
    const token = referenceToken("conversation", "source-1", "Pasted title");
    enterMention(rendered.container, token + " summarize");
    await waitFor(() =>
      expect(screen.getByTestId("conversation-reference-chip")).toBeTruthy(),
    );
    fireEvent.input(screen.getByRole("textbox"));
    fireEvent.submit(rendered.container.querySelector("form")!);
    await waitFor(() => expect(submit).toHaveBeenCalled());
    expect(
      submit.mock.calls[0]![1].additionalKwargs.conversation_references,
    ).toEqual([{ thread_id: "source-1", title: "Pasted title" }]);
  });
  it("restores custom-agent metadata after a conversation reference is removed and undone", async () => {
    const submit = rs.fn();
    const { container } = renderComposer("conversation-undo", submit);
    enterMention(container, "Review @Writer");
    fireEvent.click(screen.getByRole("option", { name: "Writer brief" }));
    await waitFor(() =>
      expect(screen.getByTestId("conversation-reference-chip")).toBeTruthy(),
    );
    const editor = screen.getByRole("textbox");
    const original = editor.cloneNode(true);
    editor.querySelector("[data-reference]")!.remove();
    fireEvent.input(editor);
    await waitFor(() =>
      expect(screen.queryByTestId("conversation-reference-chip")).toBeNull(),
    );
    editor.replaceChildren(...Array.from(original.childNodes));
    fireEvent.input(editor);
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() => expect(submit).toHaveBeenCalled());
    expect(
      submit.mock.calls[0]![1].additionalKwargs.conversation_references,
    ).toEqual([
      { thread_id: "source-1", title: "Writer brief", agent_name: "writer" },
    ]);
  });
  for (const props of [
    { ctrlKey: true },
    { altKey: true },
    { metaKey: true },
    { shiftKey: true },
    { keyCode: 229 },
  ]) {
    it(`leaves reference selection to modified/composing deletion: ${JSON.stringify(props)}`, async () => {
      const token = referenceToken("skill", "research", "research");
      const id = `reference-delete-${JSON.stringify(props)}`;
      saveDraft(id, token);
      renderComposer(id);
      await waitFor(() =>
        expect(screen.getByTestId("inline-skill-reference")).toBeTruthy(),
      );
      const editor = screen.getByRole("textbox");
      focusReferenceAt(editor, token.length);
      fireEvent.keyDown(editor, { key: "Backspace", ...props });
      expect(window.getSelection()?.isCollapsed).toBe(true);
      expect(screen.getByTestId("inline-skill-reference")).toBeTruthy();
    });
  }

  it("does not select a reference for deletion while the composer is locked", async () => {
    const token = referenceToken("skill", "research", "research");
    saveDraft("locked-delete", token);
    renderComposer("locked-delete", rs.fn(), rs.fn(), { disabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("inline-skill-reference")).toBeTruthy(),
    );
    const editor = screen.getByRole("textbox");
    focusReferenceAt(editor, token.length);
    fireEvent.keyDown(editor, { key: "Backspace" });
    expect(window.getSelection()?.isCollapsed).toBe(true);
    expect(screen.getByTestId("inline-skill-reference")).toBeTruthy();
  });
  it("offers only backend-accepted skill names while allowing compact in the mention picker", () => {
    const rejectedNames = ["a--b", "a_b", "Research", "a-", "goal", "status"];
    for (const name of [...rejectedNames, "compact"]) {
      skillCatalog.push({
        ...skillCatalog[0]!,
        name,
        description: "Test skill",
      });
    }
    const { container } = renderComposer("accepted-mention-names");
    enterMention(container, "@");
    expect(
      screen.getByRole("option", { name: "compact Test skill" }),
    ).toBeTruthy();
    for (const name of rejectedNames) {
      expect(
        screen.queryByRole("option", { name: `${name} Test skill` }),
      ).toBeNull();
    }
  });

  it("offers only builtin commands after a leading slash", () => {
    const { container } = renderComposer("builtin-slash-menu");
    enterMention(container, "/");
    expect(screen.getAllByRole("option")).toHaveLength(2);
    expect(screen.getByRole("option", { name: /^\/goal / })).toBeTruthy();
    expect(screen.getByRole("option", { name: /^\/compact / })).toBeTruthy();
  });

  it("keeps a legacy skill query as text without selecting a skill", async () => {
    const submit = rs.fn();
    const { container } = renderComposer("literal-slash-skill", submit);
    const input = enterMention(container, "/res");
    expect(screen.queryByRole("listbox")).toBeNull();
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(submit).toHaveBeenCalled());
    expect(submit.mock.calls[0]![0].text).toBe("/res");
    expect(
      submit.mock.calls[0]![1].additionalKwargs?.skill_references,
    ).toBeUndefined();
    expect(screen.queryByTestId("inline-skill-reference")).toBeNull();
  });

  it("keeps a skill inline in the middle and sends its explicit activation metadata", async () => {
    const submit = rs.fn();
    const { container } = renderComposer("skill-mention", submit);
    const input = enterMention(container, "Use @res carefully", 8);
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() =>
      expect(screen.getByTestId("inline-skill-reference")).toBeTruthy(),
    );
    const editor = container.querySelector('[contenteditable="true"]')!;
    await waitFor(() =>
      expect(editor.textContent).toBe("Use ✦research  carefully"),
    );
    fireEvent.keyDown(editor, { key: "Enter" });
    await waitFor(() => expect(submit).toHaveBeenCalled());
    expect(submit.mock.calls[0]![0].text).toBe("Use @research  carefully");
    expect(submit.mock.calls[0]![1].additionalKwargs.skill_references).toEqual([
      "research",
    ]);
  });
  it("leaves emails and cancelled or composing queries as text", () => {
    const { container } = renderComposer();
    enterMention(container, "a@example.com");
    expect(screen.queryByTestId("mention-picker")).toBeNull();
    const input = enterMention(container, "@res");
    fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
    expect(input.value).toBe("@res");
    expect(screen.queryByRole("button", { name: "Remove skill" })).toBeNull();
    fireEvent.keyDown(input, { key: "Escape" });
    expect(screen.queryByTestId("mention-picker")).toBeNull();
    expect(input.value).toBe("@res");
  });
  it("prepares the project thread, attaches once, and sends the confirmed file", async () => {
    const submit = rs.fn();
    const prepare = rs.fn();
    const { container } = renderComposer("file-mention", submit, prepare);
    enterMention(container, "Read @report");
    fireEvent.click(screen.getByRole("option", { name: "report.pdf" }));
    await waitFor(() =>
      expect(screen.getByTestId("project-attachment-chip")).toBeTruthy(),
    );
    expect(prepare).toHaveBeenCalledTimes(1);
    expect(attach).toHaveBeenCalledWith("project-1", "doc-1", "file-mention");
    enterMention(container, "Read @report");
    fireEvent.click(screen.getByRole("option", { name: "report.pdf" }));
    expect(attach).toHaveBeenCalledTimes(1);
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() => expect(submit).toHaveBeenCalled());
    expect(submit.mock.calls[0]![1].additionalKwargs.files).toEqual([
      {
        filename: "report.pdf",
        size: 10,
        path: "/mnt/user-data/uploads/report.pdf",
        status: "uploaded",
      },
    ]);
  });
  it("keeps the query after an attachment error and permits retry", async () => {
    attach.mockRejectedValueOnce(new Error("offline"));
    const { container } = renderComposer();
    const input = enterMention(container, "Read @report");
    fireEvent.click(screen.getByRole("option", { name: "report.pdf" }));
    await waitFor(() =>
      expect(screen.getByRole("alert").textContent).toContain("Could not add"),
    );
    expect(input.value).toBe("Read @report");
    expect(screen.queryByTestId("project-attachment-chip")).toBeNull();
    fireEvent.click(screen.getByRole("option", { name: "report.pdf" }));
    await waitFor(() =>
      expect(screen.getByTestId("project-attachment-chip")).toBeTruthy(),
    );
  });
  it("persists a conversation reference with its draft and sends its ID and display metadata", async () => {
    const submit = rs.fn();
    const rendered = renderComposer("reference-draft", submit);
    enterMention(rendered.container, "Review @Writer");
    fireEvent.click(screen.getByRole("option", { name: "Writer brief" }));
    await waitFor(() =>
      expect(screen.getByTestId("conversation-reference-chip")).toBeTruthy(),
    );
    fireEvent(window, new Event("pagehide"));
    rendered.unmount();
    const { container } = renderComposer("reference-draft", submit);
    await waitFor(() =>
      expect(screen.getByTestId("conversation-reference-chip")).toBeTruthy(),
    );
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() => expect(submit).toHaveBeenCalled());
    expect(submit.mock.calls[0]![1].conversationReferences).toEqual([
      "source-1",
    ]);
    expect(
      submit.mock.calls[0]![1].additionalKwargs.conversation_references,
    ).toEqual([
      { thread_id: "source-1", title: "Writer brief", agent_name: "writer" },
    ]);
  });
  it("hides conversations when the deployment disables references", () => {
    capability.enabled = false;
    const { container } = renderComposer();
    enterMention(container, "@");
    expect(screen.queryByRole("option", { name: "Writer brief" })).toBeNull();
  });
  it("the attachment button opens the file input directly", () => {
    const { container } = renderComposer();
    const fileInput =
      container.querySelector<HTMLInputElement>('input[type="file"]')!;
    const click = rs.spyOn(fileInput, "click");
    fireEvent.click(screen.getByTestId("add-attachments-button"));
    expect(click).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("mention-picker")).toBeNull();
  });
  it("the mention button keeps the reference picker and its upload action", () => {
    const { container } = renderComposer();
    const fileInput =
      container.querySelector<HTMLInputElement>('input[type="file"]')!;
    const click = rs.spyOn(fileInput, "click");
    fireEvent.click(screen.getByTestId("mention-button"));
    expect(click).not.toHaveBeenCalled();
    expect(screen.getByTestId("mention-picker")).toBeTruthy();
    expect(
      screen.getByRole("option", { name: "research Research a topic" }),
    ).toBeTruthy();
    expect(screen.getByRole("option", { name: "Upload a file" })).toBeTruthy();
    fireEvent.click(screen.getByRole("option", { name: "Upload a file" }));
    expect(click).toHaveBeenCalledTimes(1);
  });
  it("does not select upload automatically for an unknown query", () => {
    const { container } = renderComposer();
    enterMention(container, "@missing");
    const upload = screen.getByRole("option", { name: "Upload a file" });
    expect(upload.getAttribute("aria-selected")).toBe("false");
  });
  it("ignores late attachment completion after the composer is replaced", async () => {
    let finish!: (value: unknown) => void;
    attach.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const first = renderComposer("old-thread");
    enterMention(first.container, "Read @report");
    fireEvent.click(screen.getByRole("option", { name: "report.pdf" }));
    await waitFor(() => expect(attach).toHaveBeenCalled());
    first.unmount();
    const second = renderComposer("new-thread");
    enterMention(second.container, "Keep this draft");
    finish({
      filename: "report.pdf",
      size_bytes: 10,
      virtual_path: "/mnt/user-data/uploads/report.pdf",
      artifact_url: "/artifact",
    });
    await waitFor(() =>
      expect(second.container.querySelector("textarea")!.value).toBe(
        "Keep this draft",
      ),
    );
    expect(screen.queryByTestId("project-attachment-chip")).toBeNull();
  });

  it("enforces the conversation cap while allowing removal and reselection", () => {
    const { container } = renderComposer();
    for (const name of ["Writer brief", "Brief 2", "Brief 3"]) {
      enterMention(container, `Review @${name.split(" ")[0]}`);
      fireEvent.click(screen.getByRole("option", { name }));
    }
    enterMention(container, "Review @Brief");
    const fourth = screen.getByRole("option", { name: "Brief 4" });
    expect(fourth.hasAttribute("disabled")).toBe(true);
    screen.getAllByTestId("conversation-reference-chip")[0]!.remove();
    fireEvent.input(container.querySelector('[contenteditable="true"]')!);
    expect(
      screen.getByRole("option", { name: "Brief 4" }).hasAttribute("disabled"),
    ).toBe(false);
  });
});

function saveDraft(threadId: string, text: string, extra = {}) {
  writeComposerDraft(
    window.sessionStorage,
    buildComposerDraftKey({
      userId: "user-1",
      agentName: null,
      threadId,
    }),
    { text, skillName: null, ...extra },
  );
}

describe("reference review regressions", () => {
  for (const entry of ["paste", "draft"] as const) {
    it(`resolves conversation tokens from ${entry} without another editor input`, async () => {
      const text =
        referenceToken("conversation", "source-1", "Writer brief") +
        " summarize";
      if (entry === "draft") saveDraft("raw-token", text);
      const submit = rs.fn();
      const { container } = renderComposer("raw-token", submit);
      if (entry === "paste") enterMention(container, text);
      await waitFor(() =>
        expect(screen.getByTestId("conversation-reference-chip")).toBeTruthy(),
      );
      fireEvent.submit(container.querySelector("form")!);
      await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
      expect(submit.mock.calls[0]![1].conversationReferences).toEqual([
        "source-1",
      ]);
      expect(
        submit.mock.calls[0]![1].additionalKwargs.conversation_references,
      ).toEqual([{ thread_id: "source-1", title: "Writer brief" }]);
    });
  }
  it("drops disabled restored context and renders its label as ordinary text", async () => {
    capability.enabled = false;
    saveDraft(
      "disabled-restore",
      referenceToken("conversation", "source-1", "Writer brief") + " summarize",
      {
        conversationReferences: [
          { threadId: "source-1", title: "Writer brief" },
        ],
      },
    );
    const submit = rs.fn();
    const { container } = renderComposer("disabled-restore", submit);
    await waitFor(() =>
      expect(screen.queryByTestId("conversation-reference-chip")).toBeNull(),
    );
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() => expect(submit).toHaveBeenCalled());
    expect(submit.mock.calls[0]![1].conversationReferences).toBeUndefined();
    expect(submit.mock.calls[0]![0].text).toContain("@Writer brief");
  });
  it("keeps the original template field when disabled references on both sides are flattened", async () => {
    capability.enabled = false;
    const threadId = "disabled-template-refs";
    const key = buildComposerDraftKey({ userId: "user-1", threadId });
    const field = "[topic]";
    const text = `${referenceToken("conversation", "source-1", "Brief [topic]")} research ${field} ${referenceToken("conversation", "source-2", "Notes")}`;
    const start = text.indexOf(field);
    saveDraft(threadId, text, {
      suggestionPlaceholder: { start, end: start + field.length, text: field },
    });
    const warn = rs.spyOn(toast, "warning");
    const submit = rs.fn();
    const { container } = renderComposer(threadId, submit);
    const normalized = "@Brief [topic] research [topic] @Notes";
    const normalizedStart = normalized.lastIndexOf(field);

    await waitFor(() =>
      expect(readComposerDraft(window.sessionStorage, key)).toMatchObject({
        text: normalized,
        suggestionPlaceholder: {
          start: normalizedStart,
          end: normalizedStart + field.length,
          text: field,
        },
      }),
    );
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() =>
      expect(warn).toHaveBeenCalledWith(
        "Replace the suggestion placeholder before sending.",
      ),
    );
    expect(submit).not.toHaveBeenCalled();
  });
  it("uses the current capability limit on paste, edits, and picker counts", async () => {
    capability.maxReferences = 4;
    const submit = rs.fn();
    const { container } = renderComposer("cap-four", submit);
    enterMention(
      container,
      [1, 2, 3, 4, 5]
        .map((id) =>
          referenceToken("conversation", `source-${id}`, `Brief ${id}`),
        )
        .join(" "),
    );
    await waitFor(() =>
      expect(screen.getAllByTestId("conversation-reference-chip")).toHaveLength(
        4,
      ),
    );
    const editor = container.querySelector('[contenteditable="true"]')!;
    fireEvent.input(editor);
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() => expect(submit).toHaveBeenCalled());
    expect(submit.mock.calls[0]![1].conversationReferences).toEqual([
      "source-1",
      "source-2",
      "source-3",
      "source-4",
    ]);
  });
  it("does not send while conversation capability is loading", async () => {
    capability.isLoading = true;
    capability.isSuccess = false;
    const submit = rs.fn();
    const { container } = renderComposer("cap-loading", submit);
    enterMention(
      container,
      referenceToken("conversation", "source-1", "Brief"),
    );
    fireEvent.submit(container.querySelector("form")!);
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(submit).not.toHaveBeenCalled();
  });
  it("rejects pasted skill batches over the cap without losing the draft", async () => {
    const submit = rs.fn();
    const { container } = renderComposer("skill-cap", submit);
    enterMention(
      container,
      Array.from({ length: 17 }, (_, i) =>
        referenceToken("skill", `skill-${i}`, `skill-${i}`),
      ).join(" "),
    );
    fireEvent.submit(container.querySelector("form")!);
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(submit).not.toHaveBeenCalled();
    expect(screen.getAllByTestId("inline-skill-reference")).toHaveLength(17);
  });
  it("toggles an already selected skill instead of inserting duplicate tokens", async () => {
    const { container } = renderComposer("toggle-skill");
    enterMention(container, "@res");
    fireEvent.click(
      screen.getByRole("option", { name: "research Research a topic" }),
    );
    enterMention(container, "@res");
    const option = screen.getByRole("option", {
      name: "research Research a topic",
    });
    expect(option.getAttribute("aria-selected")).toBe("true");
    fireEvent.click(option);
    await waitFor(() =>
      expect(screen.queryByTestId("inline-skill-reference")).toBeNull(),
    );
  });
  it("reports skills loading and retries a failed skills query", () => {
    skillsQuery.error = new Error("offline");
    renderComposer("skill-error");
    fireEvent.click(screen.getByTestId("mention-button"));
    expect(screen.getByRole("alert").textContent).toContain("Could not load");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(skillsQuery.refetch).toHaveBeenCalledTimes(1);
  });
  it("exposes the keyboard highlight separately from actual selections", () => {
    const { container } = renderComposer("aria");
    const input = enterMention(container, "@res");
    const option = screen.getByRole("option", {
      name: "research Research a topic",
    });
    expect(option.getAttribute("aria-selected")).toBe("false");
    expect(option.id).not.toBe("");
    expect(input.getAttribute("aria-activedescendant")).toBe(option.id);
  });
  it("locks a migrated inline skill until attachment migration settles", async () => {
    let finish!: (value: unknown) => void;
    attach.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    saveDraft("new", "Read @report", { skillName: "research" });
    const materialized = rs.fn();
    const { container } = renderComposer("materialized", rs.fn(), rs.fn(), {
      draftThreadId: "new",
      onReferenceFileAttached: materialized,
    });
    await waitFor(() =>
      expect(screen.getByTestId("inline-skill-reference")).toBeTruthy(),
    );
    fireEvent.click(screen.getByTestId("mention-button"));
    fireEvent.click(screen.getByRole("option", { name: "report.pdf" }));
    await waitFor(() => expect(attach).toHaveBeenCalled());
    expect(screen.getByRole("textbox").getAttribute("contenteditable")).toBe(
      "false",
    );
    finish({
      filename: "report.pdf",
      size_bytes: 10,
      virtual_path: "/mnt/user-data/uploads/report.pdf",
      artifact_url: "/artifact",
    });
    await waitFor(() => expect(materialized).toHaveBeenCalledTimes(1));
    expect(container.textContent).toContain("✦research");
  });
});

it("announces a pending skills request in the picker", () => {
  skillsQuery.isLoading = true;
  renderComposer("skills-pending");
  fireEvent.click(screen.getByTestId("mention-button"));
  expect(screen.getByRole("listbox").getAttribute("aria-busy")).toBe("true");
  expect(screen.getByRole("status").textContent).toContain("Loading");
});

it("the picker search exposes its active option while selected state remains independent", () => {
  renderComposer("search-aria");
  fireEvent.click(screen.getByTestId("mention-button"));
  const search = screen.getByRole("combobox");
  const research = screen.getByRole("option", {
    name: "research Research a topic",
  });
  expect(search.getAttribute("aria-activedescendant")).toBe(research.id);
  expect(research.getAttribute("aria-selected")).toBe("false");
  fireEvent.keyDown(search, { key: "ArrowDown" });
  expect(search.getAttribute("aria-activedescendant")).toBe(
    screen.getByRole("option", { name: "report.pdf" }).id,
  );
  expect(research.getAttribute("aria-selected")).toBe("false");
});

it("pasted file labels never manufacture confirmed attachment context", async () => {
  const submit = rs.fn();
  const { container } = renderComposer("file-paste", submit);
  enterMention(
    container,
    referenceToken("file", "doc-1", "report.pdf") + " read",
  );
  fireEvent.submit(container.querySelector("form")!);
  await waitFor(() => expect(submit).toHaveBeenCalled());
  expect(submit.mock.calls[0]![1].additionalKwargs?.files).toBeUndefined();
  expect(attach).not.toHaveBeenCalled();
});

it("a capability rerender before send acceptance cannot revive the accepted draft", async () => {
  let accepted!: () => void;
  let release!: () => void;
  const pending = new Promise<void>((resolve) => {
    release = resolve;
  });
  const submit = rs.fn((_message, options) => {
    accepted = options.onSent;
    return pending;
  });
  const { container } = renderComposer("accepted-rerender", submit);
  enterMention(container, "Accepted task");
  fireEvent.submit(container.querySelector("form")!);
  await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
  // Opening the picker changes state without editing the submitted snapshot.
  fireEvent.click(screen.getByTestId("mention-button"));
  await waitFor(() =>
    expect(screen.getByTestId("mention-picker")).toBeTruthy(),
  );
  accepted();
  fireEvent(window, new Event("pagehide"));
  expect(Object.values(window.sessionStorage).join("\n")).not.toContain(
    "Accepted task",
  );
  release();
});

describe("reference discovery failures and polish round trips", () => {
  it("preserves restored references and blocks sending until capability retry succeeds", async () => {
    capability.enabled = false;
    capability.maxReferences = 0;
    capability.isSuccess = false;
    capability.error = new Error("503 temporary");
    const token = referenceToken("conversation", "source-1", "Writer brief");
    const text = token + " summarize";
    saveDraft("cap-error", text, {
      conversationReferences: [
        { threadId: "source-1", title: "Writer brief", agentName: "writer" },
      ],
    });
    const submit = rs.fn();
    const { container } = renderComposer("cap-error", submit);
    await waitFor(() =>
      expect(screen.getByTestId("conversation-reference-chip")).toBeTruthy(),
    );
    fireEvent.submit(container.querySelector("form")!);
    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(submit).not.toHaveBeenCalled();
    const key = buildComposerDraftKey({
      userId: "user-1",
      agentName: null,
      threadId: "cap-error",
    });
    expect(JSON.parse(window.sessionStorage.getItem(key)!).text).toBe(text);
    expect(
      JSON.parse(window.sessionStorage.getItem(key)!).conversationReferences,
    ).toEqual([
      { threadId: "source-1", title: "Writer brief", agentName: "writer" },
    ]);
    capability.refetch.mockImplementation(() => {
      capability.isSuccess = true;
      capability.enabled = true;
      capability.maxReferences = 3;
      capability.error = null;
    });
    fireEvent.click(screen.getByTestId("retry-conversation-capability"));
    expect(capability.refetch).toHaveBeenCalledTimes(1);
    // An ordinary editor update observes the recovered mock capability.
    enterMention(container, " now");
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]![1].conversationReferences).toEqual([
      "source-1",
    ]);
    expect(
      submit.mock.calls[0]![1].additionalKwargs.conversation_references[0]
        .agent_name,
    ).toBe("writer");
  });

  it("offers capability retry from the picker without a selected conversation", async () => {
    capability.enabled = false;
    capability.isSuccess = false;
    capability.error = new Error("503 temporary");
    renderComposer("picker-cap-error");
    fireEvent.click(screen.getByTestId("mention-button"));
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(capability.refetch).toHaveBeenCalledTimes(1);
  });

  it("restores reordered overlapping skill labels in the intended positions and supports undo", async () => {
    const short = referenceToken("skill", "research", "research");
    const long = referenceToken("skill", "research-tools", "research-tools");
    const original = `Use ${short} after ${long}`;
    saveDraft("polish-prefix", original);
    polish.mockResolvedValue({
      rewritten_text: "Use @research-tools first, then @research.",
      changed: true,
    });
    const submit = rs.fn();
    const { container } = renderComposer(
      "polish-prefix",
      submit,
      rs.fn(),
      {},
      false,
    );
    await waitFor(() =>
      expect(screen.getAllByTestId("inline-skill-reference")).toHaveLength(2),
    );
    fireEvent.click(screen.getByTestId("polish-input-button"));
    await waitFor(() =>
      expect(
        container.querySelector('[contenteditable="true"]')?.textContent,
      ).toBe("Use ✦research-tools first, then ✦research."),
    );
    expect(
      screen
        .getAllByTestId("inline-skill-reference")
        .map((el) => el.dataset.reference),
    ).toEqual([long, short]);
    fireEvent.click(screen.getByTestId("polish-input-button"));
    await waitFor(() =>
      expect(
        screen
          .getAllByTestId("inline-skill-reference")
          .map((el) => el.dataset.reference),
      ).toEqual([short, long]),
    );
    fireEvent.click(screen.getByTestId("polish-input-button"));
    await waitFor(() =>
      expect(
        screen
          .getAllByTestId("inline-skill-reference")
          .map((el) => el.dataset.reference),
      ).toEqual([long, short]),
    );
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]![0].text).toBe(
      "Use @research-tools first, then @research.",
    );
    expect(submit.mock.calls[0]![1].additionalKwargs.skill_references).toEqual([
      "research-tools",
      "research",
    ]);
  });
});

it("keeps cancellation available while approvals lock new input", async () => {
  const stop = rs.fn();
  renderComposer("approval-stop", rs.fn(), rs.fn(), {
    status: "streaming",
    inputLocked: true,
    onStop: stop,
  });
  expect(screen.getByRole<HTMLTextAreaElement>("textbox").disabled).toBe(true);
  const submit = screen.getByRole<HTMLButtonElement>("button", {
    name: "Stop current task",
  });
  expect(submit.disabled).toBe(false);
  fireEvent.click(submit);
  expect(stop).toHaveBeenCalledOnce();
});

function WorkerTargetStatus() {
  const panel = useWorkerPanel();
  return (
    <button
      type="button"
      disabled={!panel.canReference}
      onClick={() => panel.referenceTask("worker-0")}
    >
      Reference first worker
    </button>
  );
}

function worker(
  id: string,
  title: string,
  status: TaskSummary["task"]["status"] = "running",
  waiting = false,
): TaskSummary {
  return {
    task: {
      id,
      title,
      objective: title,
      status,
      parent_thread_id: "parent",
      parent_run_id: "run",
      updated_at: "2026-11-01T12:00:00Z",
      revision: 1,
    },
    assignment: { thread_id: `coord-worker-${id}`, assistant_id: "lead_agent" },
    execution: null,
    waiting_for_input: waiting,
    authorization_required: false,
  };
}

describe("background worker mentions", () => {
  it("keeps a recorded zero caret after the reference button takes focus", () => {
    saveDraft("worker-start", "please review");
    renderComposer("worker-start", rs.fn(), rs.fn(), {}, true, [
      worker("worker-0", "Review"),
    ]);
    const editor = screen.getByRole<HTMLTextAreaElement>("textbox");
    editor.focus();
    editor.setSelectionRange(0, 0);
    fireEvent.select(editor);
    const button = screen.getByRole("button", {
      name: "Reference first worker",
    });
    button.focus();
    fireEvent.click(button);
    expect(readReferenceEditor(screen.getByRole("textbox"))).toBe(
      `${referenceToken("worker", "worker-0", "Review")} please review`,
    );
  });

  it.each([false, true])(
    "appends to an untouched draft (switched threads %s)",
    (switched) => {
      saveDraft("worker-untouched", "please review");
      const view = renderComposer(
        switched ? "other-worker-thread" : "worker-untouched",
        rs.fn(),
        rs.fn(),
        {},
        true,
        [worker("worker-0", "Review")],
      );
      if (switched) {
        enterMention(view.container, "another draft", 3);
        view.rerenderThread("worker-untouched");
      }
      const button = screen.getByRole("button", {
        name: "Reference first worker",
      });
      button.focus();
      fireEvent.click(button);
      expect(readReferenceEditor(screen.getByRole("textbox"))).toBe(
        `please review ${referenceToken("worker", "worker-0", "Review")} `,
      );
    },
  );

  it.each([
    [
      "  Compile   client ",
      "Compile server",
      "Compile client",
      "Compile server",
    ],
    ["Compile", "Compile", "#worker-01", "#worker-02"],
    ["Build", "", "#worker-01", "#worker-02"],
  ])(
    "distinguishes same-title completed workers with objectives %j and %j",
    (first, second, firstDetail, secondDetail) => {
      const workers = [
        worker("worker-01", "Build", "succeeded"),
        worker("worker-02", "Build", "succeeded"),
      ];
      workers[0]!.task.objective = first;
      workers[1]!.task.objective = second;
      renderComposer("worker-duplicates", rs.fn(), rs.fn(), {}, true, workers);
      fireEvent.click(screen.getByTestId("mention-button"));
      const option = (detail: string) =>
        screen.getByRole("option", { name: `Build ${detail} Completed` });
      expect(option(firstDetail).textContent).toContain(firstDetail);
      expect(option(secondDetail).textContent).toContain(secondDetail);
      fireEvent.change(screen.getByRole("combobox"), {
        target: { value: secondDetail },
      });
      expect(screen.queryByText(firstDetail)).toBeNull();
      fireEvent.click(option(secondDetail));
      expect(
        screen.getByTestId("worker-reference-chip").dataset.reference,
      ).toBe(referenceToken("worker", "worker-02", "Build"));
    },
  );

  it("ignores one-click references during project document attachment", async () => {
    let finish!: (value: unknown) => void;
    attach.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const referenceButton = () =>
      screen.getByRole<HTMLButtonElement>("button", {
        name: "Reference first worker",
      });
    const prepare = rs.fn(() => referenceButton().click());
    const { container } = renderComposer(
      "attach-worker-lock",
      rs.fn(),
      prepare,
      {},
      true,
      [worker("worker-0", "Review")],
    );
    expect(referenceButton().disabled).toBe(false);
    const input = enterMention(container, "Read @report");
    fireEvent.click(screen.getByRole("option", { name: "report.pdf" }));
    await waitFor(() => expect(attach).toHaveBeenCalledOnce());
    expect(referenceButton().disabled).toBe(true);
    referenceButton().click();
    expect(screen.queryByTestId("worker-reference-chip")).toBeNull();
    expect(input.value).toBe("Read @report");

    finish({
      filename: "report.pdf",
      size_bytes: 10,
      virtual_path: "/mnt/user-data/uploads/report.pdf",
      artifact_url: "/artifact",
    });
    await waitFor(() =>
      expect(screen.getByTestId("project-attachment-chip")).toBeTruthy(),
    );
    expect(referenceButton().disabled).toBe(false);
  });

  it("disables one-click references while polishing the draft", async () => {
    let finish!: (value: unknown) => void;
    polish.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const draft = "Review this draft";
    saveDraft("polish-worker-lock", draft);
    renderComposer("polish-worker-lock", rs.fn(), rs.fn(), {}, false, [
      worker("worker-0", "Review"),
    ]);
    const referenceButton = screen.getByRole<HTMLButtonElement>("button", {
      name: "Reference first worker",
    });
    expect(referenceButton.disabled).toBe(false);
    fireEvent.click(screen.getByTestId("polish-input-button"));
    await waitFor(() => expect(polish).toHaveBeenCalledOnce());
    expect(referenceButton.disabled).toBe(true);
    referenceButton.click();
    expect(screen.queryByTestId("worker-reference-chip")).toBeNull();
    expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe(draft);

    finish({ rewritten_text: draft, changed: false });
    await waitFor(() => expect(referenceButton.disabled).toBe(false));
  });

  it("omits the worker group with no workers and unregisters on a worker thread", () => {
    const empty = renderComposer("no-workers", rs.fn(), rs.fn(), {}, true, []);
    fireEvent.click(screen.getByTestId("mention-button"));
    expect(
      screen.queryByRole("group", { name: "Background workers" }),
    ).toBeNull();
    empty.unmount();

    const view = renderComposer("worker-parent", rs.fn(), rs.fn(), {}, true, [
      worker("worker-0", "Review"),
    ]);
    const target = screen.getByRole<HTMLButtonElement>("button", {
      name: "Reference first worker",
    });
    expect(target.disabled).toBe(false);
    view.rerenderThread("coord-worker-review", false);
    expect(target.disabled).toBe(true);
    fireEvent.click(screen.getByTestId("mention-button"));
    expect(
      screen.queryByRole("group", { name: "Background workers" }),
    ).toBeNull();
  });

  it("puts workers first and filters by title or localized status", () => {
    renderComposer("worker-options", rs.fn(), rs.fn(), {}, true, [
      worker("finished", "Summarize", "succeeded"),
      worker("waiting", "Review", "running", true),
      worker("queued", "Extract", "queued"),
    ]);
    fireEvent.click(screen.getByTestId("mention-button"));
    const groups = within(screen.getByRole("listbox")).getAllByRole("group");
    expect(groups[0]?.getAttribute("aria-label")).toBe("Background workers");
    expect(
      within(groups[0]!)
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual([
      "ReviewWaiting for input",
      "ExtractQueued",
      "SummarizeCompleted",
    ]);
    const search = screen.getByRole("combobox");
    fireEvent.change(search, { target: { value: "waiting for input" } });
    expect(
      screen.getByRole("option", { name: "Review Waiting for input" }),
    ).toBeTruthy();
    expect(screen.queryByRole("option", { name: "Extract Queued" })).toBeNull();
    fireEvent.change(search, { target: { value: "SUMMARIZE" } });
    expect(
      screen.getByRole("option", { name: "Summarize Completed" }),
    ).toBeTruthy();
    expect(
      screen.queryByRole("option", { name: "Review Waiting for input" }),
    ).toBeNull();
    expect(screen.queryByText("Select up to 8 worker references.")).toBeNull();
  });

  it("allows a selected worker to toggle off when eight references are selected", () => {
    const workers = Array.from({ length: 9 }, (_, index) =>
      worker(`worker-${index}`, `Reader ${index}`),
    );
    saveDraft(
      "worker-cap",
      workers
        .slice(0, 8)
        .map(({ task }) => referenceToken("worker", task.id, task.title!))
        .join(" "),
    );
    renderComposer("worker-cap", rs.fn(), rs.fn(), {}, true, workers);
    fireEvent.click(screen.getByTestId("mention-button"));
    expect(screen.getByText("Select up to 8 worker references.")).toBeTruthy();
    expect(
      screen.getByRole<HTMLButtonElement>("option", {
        name: "Reader 8 Running",
      }).disabled,
    ).toBe(true);
    const selected = screen.getByRole<HTMLButtonElement>("option", {
      name: "Reader 0 Running",
    });
    expect(selected.disabled).toBe(false);
    expect(selected.getAttribute("aria-selected")).toBe("true");
    fireEvent.click(selected);
    expect(screen.getAllByTestId("worker-reference-chip")).toHaveLength(7);
    fireEvent.click(screen.getByTestId("mention-button"));
    expect(
      screen.getByRole<HTMLButtonElement>("option", {
        name: "Reader 8 Running",
      }).disabled,
    ).toBe(false);
  });

  it("submits readable labels and structured, enriched worker metadata", async () => {
    const submit = rs.fn();
    const { container } = renderComposer(
      "coord-worker-meeting",
      submit,
      rs.fn(),
      {},
      true,
      [worker("review", "Review稿 🦌", "cancelled")],
    );
    enterMention(container, "Continue @rev");
    fireEvent.click(
      screen.getByRole("option", { name: "Review稿 🦌 Cancelled" }),
    );
    const chip = screen.getByTestId("worker-reference-chip");
    expect(chip.getAttribute("contenteditable")).toBe("false");
    expect(chip.dataset.referenceKind).toBe("worker");
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" });
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]![0].text).toBe("Continue @Review稿 🦌 ");
    expect(submit.mock.calls[0]![1].additionalKwargs.worker_references).toEqual(
      [
        {
          task_id: "review",
          title: "Review稿 🦌",
          worker_thread_id: "coord-worker-review",
          mention_spans: [{ start: 9, end: 20 }],
        },
      ],
    );
  });

  it("keeps the original draft if Input Polish drops a single worker placeholder", async () => {
    const token = referenceToken("worker", "review", "Review稿 🦌");
    const draft = `Continue ${token} now`;
    saveDraft("polish-worker", draft);
    const failed = rs.spyOn(toast, "error");
    polish.mockResolvedValue({
      rewritten_text: "Continue the review.",
      changed: true,
    });
    renderComposer("polish-worker", rs.fn(), rs.fn(), {}, false, [
      worker("review", "Review稿 🦌"),
    ]);
    fireEvent.click(screen.getByTestId("polish-input-button"));
    await waitFor(() =>
      expect(failed).toHaveBeenCalledWith(
        enUS.inputBox.inputPolishReferenceMismatch,
      ),
    );
    expect(readReferenceEditor(screen.getByRole("textbox"))).toBe(draft);
    expect(polish).toHaveBeenCalledWith(
      expect.objectContaining({ text: "Continue [[DEERFLOW_REF_1]] now" }),
      expect.anything(),
    );
  });

  it("sends the selected worker in its report clause when polish moves identical plain text first", async () => {
    const token = referenceToken("worker", "report", "Build");
    const draft = `Ask ${token} for its report, then quote the text @Build.`;
    saveDraft("polish-literal-worker", draft);
    polish.mockImplementation(async ({ text }: { text: string }) => {
      const selection = text.slice("Ask ".length, text.indexOf(" for its"));
      return {
        rewritten_text: `Quote the text @Build, then ask ${selection} for its report.`,
        changed: true,
      };
    });
    const submit = rs.fn();
    const { container } = renderComposer(
      "polish-literal-worker",
      submit,
      rs.fn(),
      {},
      false,
      [worker("report", "Build")],
    );
    fireEvent.click(screen.getByTestId("polish-input-button"));
    const editor = screen.getByRole("textbox");
    await waitFor(() =>
      expect(readReferenceEditor(editor)).toBe(
        `Quote the text @Build, then ask ${token} for its report.`,
      ),
    );
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(submit.mock.calls[0]![0].text).toBe(
      "Quote the text @Build, then ask @Build for its report.",
    );
    expect(submit.mock.calls[0]![1].additionalKwargs.worker_references).toEqual(
      [
        {
          task_id: "report",
          title: "Build",
          worker_thread_id: "coord-worker-report",
          mention_spans: [{ start: 32, end: 38 }],
        },
      ],
    );
  });
});

it("rejects busy input with worker references and keeps the draft", async () => {
  const busy = rs.fn().mockResolvedValue(undefined);
  const info = rs.spyOn(toast, "info");
  const tokens = [
    referenceToken("worker", "worker-0", "Review"),
    referenceToken("worker", "worker-1", "Build"),
  ];
  const draft = `Send ${tokens[0]} and ${tokens[1]} an update`;
  saveDraft("busy-worker", draft);
  const { container } = renderComposer(
    "busy-worker",
    rs.fn(),
    rs.fn(),
    { status: "streaming", onBusySubmit: busy, canCreateRuns: true },
    true,
    [worker("worker-0", "Review"), worker("worker-1", "Build")],
  );
  expect(
    screen.getByRole<HTMLButtonElement>("button", {
      name: "Reference first worker",
    }).disabled,
  ).toBe(true);
  fireEvent.click(screen.getByTestId("mention-button"));
  expect(
    screen.queryByRole("group", { name: "Background workers" }),
  ).toBeNull();
  fireEvent.submit(container.querySelector("form")!);
  await waitFor(() =>
    expect(info).toHaveBeenCalledWith(enUS.inputBox.runInputUnsupported),
  );
  expect(busy).not.toHaveBeenCalled();
  expect(readReferenceEditor(screen.getByRole("textbox"))).toBe(draft);
  expect(
    screen
      .getAllByTestId("worker-reference-chip")
      .map((chip) => chip.dataset.reference),
  ).toEqual(tokens);
});

it.each(["reorder", "drop", "duplicate", "strip"] as const)(
  "keeps same-title worker identities when Input Polish tries to %s placeholders",
  async (rewrite) => {
    const staging = referenceToken("worker", "staging", "Build");
    const production = referenceToken("worker", "production", "Build");
    const draft = `Ask ${staging} to test staging, then ask ${production} to test production.`;
    saveDraft("polish-same-title", draft);
    const failed = rs.spyOn(toast, "error");
    polish.mockImplementation(async ({ text }: { text: string }) => {
      const [first, second] = text.match(/\[\[DEERFLOW_REF_\d+\]\]/g) ?? [
        "@Build",
        "@Build",
      ];
      const rewritten = {
        reorder: `Ask ${second} to test production, then ask ${first} to test staging.`,
        drop: `Ask ${second} to test production.`,
        duplicate: `Ask ${second} to test production, then ask ${first} and ${first} to test staging.`,
        strip:
          "Ask @Build to test production, then ask @Build to test staging.",
      };
      return { rewritten_text: rewritten[rewrite], changed: true };
    });
    const submit = rs.fn();
    const { container } = renderComposer(
      "polish-same-title",
      submit,
      rs.fn(),
      {},
      false,
      [worker("staging", "Build"), worker("production", "Build")],
    );
    fireEvent.click(screen.getByTestId("polish-input-button"));
    const editor = screen.getByRole("textbox");

    if (rewrite === "reorder") {
      await waitFor(() =>
        expect(readReferenceEditor(editor)).toBe(
          `Ask ${production} to test production, then ask ${staging} to test staging.`,
        ),
      );
      fireEvent.submit(container.querySelector("form")!);
      await waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
      const text = submit.mock.calls[0]![0].text as string;
      const refs = submit.mock.calls[0]![1].additionalKwargs.worker_references;
      expect(
        refs.map(
          ({
            task_id,
            mention_spans,
          }: {
            task_id: string;
            mention_spans: { start: number }[];
          }) => [task_id, text.slice(mention_spans[0]!.start).split(/[,.]/)[0]],
        ),
      ).toEqual([
        ["production", "@Build to test production"],
        ["staging", "@Build to test staging"],
      ]);
    } else {
      await waitFor(() =>
        expect(failed).toHaveBeenCalledWith(
          enUS.inputBox.inputPolishReferenceMismatch,
        ),
      );
      expect(readReferenceEditor(editor)).toBe(draft);
    }
  },
);

it("rejects a pasted draft with more than eight unique workers", async () => {
  const submit = rs.fn();
  const warning = rs.spyOn(toast, "warning");
  try {
    const tokens = Array.from({ length: 9 }, (_, index) =>
      referenceToken("worker", `worker-${index}`, `Worker ${index}`),
    );
    saveDraft("too-many-workers", tokens.join(" "));
    const { container } = renderComposer(
      "too-many-workers",
      submit,
      rs.fn(),
      {},
      true,
      [],
    );
    fireEvent.submit(container.querySelector("form")!);
    await waitFor(() =>
      expect(warning).toHaveBeenCalledWith("Select up to 8 worker references."),
    );
    expect(submit).not.toHaveBeenCalled();
    expect(screen.getAllByTestId("worker-reference-chip")).toHaveLength(9);
  } finally {
    warning.mockRestore();
  }
});
