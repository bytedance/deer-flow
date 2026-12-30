import type { Message } from "@langchain/langgraph-sdk";
import { afterEach, describe, expect, it, rs } from "@rstest/core";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";

import {
  useWorkerPanel,
  WorkerPanelProvider,
} from "@/components/workspace/coordination/context";
import { MessageListItem } from "@/components/workspace/messages/message-list-item";
import { type TaskSummary } from "@/core/coordination/types";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { zhCN } from "@/core/i18n/locales/zh-CN";
import * as messageUtils from "@/core/messages/utils";

// The unit under test is the row's copy-data memo, not message rendering.
// Stubbing the markdown pipeline also removes its first-render suspension:
// when a settled body suspends, React restarts the render attempt and
// legitimately re-runs useMemo factories, which would make call counts
// depend on microtask timing instead of the memo's own deps.
rs.mock("@/components/workspace/messages/markdown-content", () => ({
  MarkdownContent: () => null,
}));

// Count calls to the copy-data derivation itself. The render path reads the
// message content for the body (markdown, reasoning, tasks), so content
// getters cannot distinguish rendering reads from copy derivation — the spy
// on the derived entry point can.
const copyDataCalls = rs.spyOn(messageUtils, "getMessageCopyData");

function makeMessage(type: "human" | "ai"): Message {
  return {
    id: `${type}-1`,
    type,
    content: "copy me",
  } as unknown as Message;
}

function withI18n(ui: React.ReactElement) {
  return (
    <I18nContext.Provider
      value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
    >
      {ui}
    </I18nContext.Provider>
  );
}

function renderRow(
  message: Message,
  {
    showCopyButton,
    isLoading = false,
  }: { showCopyButton: boolean; isLoading?: boolean },
) {
  return render(
    withI18n(
      <MessageListItem
        message={message}
        threadId="thread-1"
        showCopyButton={showCopyButton}
        isLoading={isLoading}
      />,
    ),
  );
}

afterEach(cleanup);
afterEach(() => {
  copyDataCalls.mockClear();
});

describe("MessageListItem edit shortcuts during IME composition", () => {
  function openEditor() {
    const onEditAndRegenerate = rs.fn(async () => true);
    const view = render(
      withI18n(
        <MessageListItem
          message={makeMessage("human")}
          threadId="thread-1"
          canEdit
          onEditAndRegenerate={onEditAndRegenerate}
        />,
      ),
    );
    fireEvent.click(
      view.getByRole("button", { name: enUS.common.editAndRerun }),
    );
    const editor = view.getByRole("textbox");
    fireEvent.change(editor, { target: { value: "unfinished draft" } });
    return { view, editor, onEditAndRegenerate };
  }

  it.each([
    { key: "Escape", isComposing: true },
    { key: "Escape", keyCode: 229 },
    { key: "Enter", ctrlKey: true, isComposing: true },
    { key: "Enter", ctrlKey: true, keyCode: 229 },
    { key: "Enter", metaKey: true, isComposing: true },
    { key: "Enter", metaKey: true, keyCode: 229 },
  ])("leaves the draft and composing key untouched: %j", async (event) => {
    const { view, editor, onEditAndRegenerate } = openEditor();
    await act(async () => {
      expect(fireEvent.keyDown(editor, event)).toBe(true);
    });
    expect(view.getByRole("textbox")).toBe(editor);
    expect(view.getByDisplayValue("unfinished draft")).toBe(editor);
    expect(onEditAndRegenerate).not.toHaveBeenCalled();
  });

  it("still cancels with Escape outside composition", () => {
    const { view, editor, onEditAndRegenerate } = openEditor();
    fireEvent.keyDown(editor, { key: "Escape" });
    expect(view.queryByRole("textbox")).toBeNull();
    expect(onEditAndRegenerate).not.toHaveBeenCalled();
  });

  it.each([{ ctrlKey: true }, { metaKey: true }])(
    "still submits with modified Enter outside composition: %j",
    async (modifier) => {
      const { view, editor, onEditAndRegenerate } = openEditor();
      await act(async () => {
        fireEvent.keyDown(editor, { key: "Enter", ...modifier });
      });
      expect(onEditAndRegenerate).toHaveBeenCalledExactlyOnceWith(
        "unfinished draft",
      );
      expect(view.queryByRole("textbox")).toBeNull();
    },
  );

  it("submits only the original text of an unchanged image-bearing turn", async () => {
    const onEditAndRegenerate = rs.fn(async () => true);
    const imageUrl = "data:image/png;base64,YQ==";
    const message = {
      ...makeMessage("human"),
      content: [
        {
          type: "text-plain",
          mime_type: "text/plain",
          text: "attachment body",
        },
        {
          type: "text",
          text: "<current_uploads>example</current_uploads> compare",
        },
        { type: "image_url", image_url: { url: imageUrl } },
        { type: "input_text", text: "these images\n" },
      ],
    } as unknown as Message;
    expect(messageUtils.getMessageCopyData(message)).toBe(
      `compare\n![image](${imageUrl})`,
    );
    const view = render(
      withI18n(
        <MessageListItem
          message={message}
          threadId="thread-1"
          canEdit
          onEditAndRegenerate={onEditAndRegenerate}
        />,
      ),
    );
    fireEvent.click(
      view.getByRole("button", { name: enUS.common.editAndRerun }),
    );
    expect((view.getByRole("textbox") as HTMLTextAreaElement).value).toBe(
      "<current_uploads>example</current_uploads> compare\nthese images\n",
    );
    const submitButton = view.getByRole("button", {
      name: enUS.common.updateAndRerun,
    }) as HTMLButtonElement;
    expect(submitButton.disabled).toBe(false);
    await act(async () => {
      fireEvent.click(submitButton);
    });
    expect(onEditAndRegenerate).toHaveBeenCalledExactlyOnceWith(
      "<current_uploads>example</current_uploads> compare\nthese images",
    );
    expect(view.queryByRole("textbox")).toBeNull();
  });

  it("keeps Update and rerun disabled for a whitespace-only draft", async () => {
    const { view, editor, onEditAndRegenerate } = openEditor();
    fireEvent.change(editor, { target: { value: "  \n\t  " } });
    const submitButton = view.getByRole("button", {
      name: enUS.common.updateAndRerun,
    }) as HTMLButtonElement;
    expect(submitButton.disabled).toBe(true);
    await act(async () => {
      fireEvent.keyDown(editor, { key: "Enter", ctrlKey: true });
    });
    expect(onEditAndRegenerate).not.toHaveBeenCalled();
  });
});

describe("MessageListItem copy-data derivation guard", () => {
  it("derives no copy data for an assistant row that never renders the toolbar", () => {
    const message = makeMessage("ai");

    const view = renderRow(message, { showCopyButton: false });
    expect(copyDataCalls).toHaveBeenCalledTimes(0);

    // The sole call site passes showCopyButton only for non-assistant rows;
    // the memo must stay gated so settled assistant rows skip the derivation
    // entirely (the pre-memo call sat behind the same toolbar guard).
    view.rerender(
      withI18n(
        <MessageListItem
          message={message}
          threadId="thread-1"
          showCopyButton={false}
          isLoading={false}
        />,
      ),
    );
    expect(copyDataCalls).toHaveBeenCalledTimes(0);
  });

  it("derives a human row's copy data once and reuses it across re-renders", () => {
    const message = makeMessage("human");

    const view = renderRow(message, { showCopyButton: true });
    expect(copyDataCalls).toHaveBeenCalledTimes(1);

    view.rerender(
      withI18n(
        <MessageListItem
          message={message}
          threadId="thread-1"
          showCopyButton={true}
          isLoading={false}
        />,
      ),
    );
    expect(copyDataCalls).toHaveBeenCalledTimes(1);
  });

  it("skips copy data while the toolbar is hidden during loading", () => {
    const message = makeMessage("human");

    renderRow(message, { showCopyButton: true, isLoading: true });

    expect(copyDataCalls).toHaveBeenCalledTimes(0);
  });
});

describe("MessageListItem conversation reference chip", () => {
  it.each([
    ["en-US", enUS, "Untitled"],
    ["zh-CN", zhCN, "未命名"],
  ] as const)(
    "names an untitled referenced chat in the UI language (%s)",
    (locale, t, expected) => {
      const message = {
        id: "human-ref",
        type: "human",
        content: "compare these",
        additional_kwargs: {
          conversation_references: [{ thread_id: "thread-2", title: "" }],
        },
      } as unknown as Message;
      const view = render(
        <I18nContext.Provider value={{ locale, setLocale: () => undefined, t }}>
          <MessageListItem
            message={message}
            threadId="thread-1"
            showCopyButton={false}
            isLoading={false}
          />
        </I18nContext.Provider>,
      );
      const chips = view.getByTestId("message-conversation-references");
      expect(chips.textContent).toBe(expected);
    },
  );
});

describe("MessageListItem edit lock while a goal is set", () => {
  function renderHumanRow(
    flags: { canEdit?: boolean; editLockedByGoal?: boolean },
    locale: "en-US" | "zh-CN" = "en-US",
  ) {
    return render(
      <I18nContext.Provider
        value={{
          locale,
          setLocale: () => undefined,
          t: locale === "en-US" ? enUS : zhCN,
        }}
      >
        <MessageListItem
          message={makeMessage("human")}
          threadId="thread-1"
          showCopyButton
          onEditAndRegenerate={async () => true}
          {...flags}
        />
      </I18nContext.Provider>,
    );
  }

  it("shows a locked pencil that explains itself and opens no editor", async () => {
    const view = renderHumanRow({ editLockedByGoal: true });
    const pencil = screen.getByRole("button", { name: "Edit and rerun" });
    expect(pencil.getAttribute("aria-disabled")).toBe("true");
    // Only the icon is dimmed, so the keyboard focus ring keeps full contrast.
    expect(pencil.className.split(" ")).not.toContain(
      "aria-disabled:opacity-50",
    );
    expect(pencil.querySelector("svg")?.getAttribute("class")).toContain(
      "opacity-50",
    );
    const description = document.getElementById(
      pencil.getAttribute("aria-describedby")!,
    );
    expect(description?.textContent).toBe(
      "Editing is off while a goal is set. Run /goal clear to edit.",
    );

    fireEvent.click(pencil);
    expect(view.container.querySelector("textarea")).toBeNull();

    // The tooltip opens on keyboard focus, and the toolbar shows while focus
    // is inside it, so the locked pencil is visible to keyboard users.
    await act(async () => {
      pencil.focus();
    });
    expect(
      (await screen.findAllByText(enUS.inputBox.goalBar.editLocked)).length,
    ).toBeGreaterThan(1);
    expect(screen.getByTestId("message-toolbar").className).toContain(
      "focus-within:opacity-100",
    );
  });

  it("explains the lock in zh-CN", () => {
    renderHumanRow({ editLockedByGoal: true }, "zh-CN");
    const pencil = screen.getByRole("button", { name: "编辑并重新运行" });
    expect(
      document.getElementById(pencil.getAttribute("aria-describedby")!)
        ?.textContent,
    ).toBe("设置了目标时不能编辑，先运行 /goal clear 清除目标。");
  });

  it("keeps the normal pencil when edit is allowed", () => {
    const view = renderHumanRow({ canEdit: true });
    const pencil = screen.getByRole("button", { name: "Edit and rerun" });
    expect(pencil.hasAttribute("aria-disabled")).toBe(false);
    fireEvent.click(pencil);
    expect(view.container.querySelector("textarea")).not.toBeNull();
  });

  it("renders no pencil when neither flag is set", () => {
    renderHumanRow({});
    expect(screen.queryByRole("button", { name: "Edit and rerun" })).toBeNull();
  });
});

describe("MessageListItem worker references during edit replay", () => {
  it.each(["execution", "original"])(
    "keeps the second same-title worker when editing a model control with %s offsets",
    async (coordinates) => {
      const prefix = "这次用 ds： ";
      const body = "取消 @日报 并保留 @日报";
      const original = prefix + body;
      const text = coordinates === "execution" ? body : original;
      const workers = [text.indexOf("@"), text.lastIndexOf("@")].map(
        (start, index) => ({
          task_id: `task-${index + 1}`,
          title: "日报",
          mention_spans: [{ start, end: start + 3 }],
        }),
      );
      const onEditAndRegenerate = rs.fn(async () => true);
      render(
        withI18n(
          <MessageListItem
            message={{
              type: "human",
              content: [{ type: "text", text: body }],
              additional_kwargs: {
                model_control: {
                  version: 1,
                  original_text: original,
                  execution_text: body,
                  ...(coordinates === "execution"
                    ? { worker_span_offset: prefix.length }
                    : {}),
                },
                worker_references: workers,
              },
            }}
            threadId="parent"
            canEdit
            onEditAndRegenerate={onEditAndRegenerate}
          />,
        ),
      );
      expect(screen.getByText(original)).toBeDefined();
      expect(screen.getAllByTestId("worker-reference-chip")).toHaveLength(2);
      fireEvent.click(
        screen.getByRole("button", { name: enUS.common.editAndRerun }),
      );
      const edited = prefix + "保留 @日报";
      fireEvent.change(screen.getByDisplayValue(original), {
        target: { value: edited },
      });
      await act(async () =>
        fireEvent.click(
          screen.getByRole("button", { name: enUS.common.updateAndRerun }),
        ),
      );
      expect(onEditAndRegenerate).toHaveBeenCalledExactlyOnceWith(edited, [
        {
          task_id: "task-2",
          title: "日报",
          mention_spans: [{ start: edited.indexOf("@"), end: edited.length }],
        },
      ]);
    },
  );

  it.each([" then ask @bootstrap", ""])(
    "submits the legacy worker without claiming the skill in 'Use @bootstrap%s'",
    async (suffix) => {
      const workers = [{ task_id: "w1", title: "bootstrap" }];
      const onEditAndRegenerate = rs.fn(async () => true);
      render(
        withI18n(
          <MessageListItem
            message={{
              ...makeMessage("human"),
              content: `Use @bootstrap${suffix}`,
              additional_kwargs: {
                skill_references: ["bootstrap"],
                worker_references: workers,
              },
            }}
            threadId="parent"
            canEdit
            onEditAndRegenerate={onEditAndRegenerate}
          />,
        ),
      );
      fireEvent.click(
        screen.getByRole("button", { name: enUS.common.editAndRerun }),
      );
      const text = `Please use @bootstrap${suffix}`;
      fireEvent.change(screen.getByRole("textbox"), {
        target: { value: text },
      });
      await act(async () =>
        fireEvent.click(
          screen.getByRole("button", { name: enUS.common.updateAndRerun }),
        ),
      );
      expect(onEditAndRegenerate).toHaveBeenCalledExactlyOnceWith(
        text,
        workers,
      );
    },
  );

  function editWorkers(
    secondTitle?: string,
    singleWorkerText = "Review @Build",
  ) {
    const text = secondTitle
      ? `Compare @Build with @${secondTitle}`
      : singleWorkerText;
    const firstStart = text.indexOf("@Build");
    const onEditAndRegenerate = rs.fn(async () => true);
    render(
      withI18n(
        <MessageListItem
          message={{
            ...makeMessage("human"),
            content: text,
            additional_kwargs: {
              worker_references: [
                {
                  task_id: "task-1",
                  title: "Build",
                  mention_spans: [{ start: firstStart, end: firstStart + 6 }],
                },
                ...(secondTitle
                  ? [
                      {
                        task_id: "task-2",
                        title: secondTitle,
                        mention_spans: [{ start: 20, end: text.length }],
                      },
                    ]
                  : []),
              ],
            },
          }}
          threadId="parent"
          canEdit
          onEditAndRegenerate={onEditAndRegenerate}
        />,
      ),
    );
    fireEvent.click(
      screen.getByRole("button", { name: enUS.common.editAndRerun }),
    );
    return {
      editor: screen.getByRole("textbox"),
      submit: screen.getByRole<HTMLButtonElement>("button", {
        name: enUS.common.updateAndRerun,
      }),
      onEditAndRegenerate,
    };
  }

  it.each([
    ["Build report", "Only summarize @Build report", 15],
    ["Build report", "Compare @Build report", 8],
    ["Build", "Compare with @Build", 13],
  ] as const)(
    "keeps the second worker when editing %s to %s",
    async (title, text, start) => {
      const { editor, submit, onEditAndRegenerate } = editWorkers(title);
      fireEvent.change(editor, { target: { value: `  ${text}  ` } });
      expect(screen.queryByRole("alert")).toBeNull();
      expect(submit.disabled).toBe(false);
      await act(async () => fireEvent.click(submit));
      expect(onEditAndRegenerate).toHaveBeenCalledExactlyOnceWith(text, [
        {
          task_id: "task-2",
          title,
          mention_spans: [{ start, end: text.length }],
        },
      ]);
    },
  );

  it("lets a rewrite attach the worker to the second matching mention", async () => {
    const { editor, submit, onEditAndRegenerate } = editWorkers(
      undefined,
      "Ask @Build to add tests",
    );
    const text = "Quote @Build, then ask @Build to add unit tests";
    fireEvent.change(editor, { target: { value: text } });
    expect(submit.disabled).toBe(true);
    expect(
      screen.getByRole("button", { name: "Reference Build at mention 1" }),
    ).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: "Reference Build at mention 2" }),
    );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(submit.disabled).toBe(false);
    await act(async () => fireEvent.click(submit));
    expect(onEditAndRegenerate).toHaveBeenCalledExactlyOnceWith(text, [
      {
        task_id: "task-1",
        title: "Build",
        mention_spans: [{ start: 23, end: 29 }],
      },
    ]);
  });

  it("requires reselection when a rewrite leaves one mention for two workers of the same name", async () => {
    const { editor, submit, onEditAndRegenerate } = editWorkers("Build");
    const text = "Only summarize @Build";
    fireEvent.change(editor, { target: { value: text } });
    expect(screen.getByRole("alert").textContent).toBe(
      enUS.inputBox.reselectEditedWorkers,
    );
    expect(submit.disabled).toBe(true);
    await act(async () =>
      fireEvent.keyDown(editor, { key: "Enter", ctrlKey: true }),
    );
    expect(onEditAndRegenerate).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole("button", { name: "Reference Build (task-2)" }),
    );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(submit.disabled).toBe(false);
    await act(async () => fireEvent.click(submit));
    expect(onEditAndRegenerate).toHaveBeenCalledExactlyOnceWith(text, [
      {
        task_id: "task-2",
        title: "Build",
        mention_spans: [{ start: 15, end: 21 }],
      },
    ]);
  });

  it.each([false, true])(
    "reruns a whole-draft rewrite with the surviving worker only if still selected (removed %s)",
    async (removed) => {
      const { editor, submit, onEditAndRegenerate } = editWorkers(
        undefined,
        "Ask @Build to add tests",
      );
      if (removed) {
        fireEvent.click(
          screen.getByRole("button", { name: "Remove reference to Build" }),
        );
      }
      const text = "Please ask @Build to add unit tests";
      fireEvent.change(editor, { target: { value: text } });
      expect(screen.queryByRole("alert")).toBeNull();
      expect(submit.disabled).toBe(false);
      await act(async () => fireEvent.click(submit));
      expect(onEditAndRegenerate).toHaveBeenCalledExactlyOnceWith(
        text,
        removed
          ? []
          : [
              {
                task_id: "task-1",
                title: "Build",
                mention_spans: [{ start: 11, end: 17 }],
              },
            ],
      );
    },
  );

  it("reruns with no reference when the rewritten label is part of a longer word", async () => {
    const { editor, submit, onEditAndRegenerate } = editWorkers(
      undefined,
      "Ask @Build to add tests",
    );
    const text = "Please ask @Builder to add unit tests";
    fireEvent.change(editor, { target: { value: text } });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(submit.disabled).toBe(false);
    await act(async () => fireEvent.click(submit));
    expect(onEditAndRegenerate).toHaveBeenCalledExactlyOnceWith(text, []);
  });

  it("keeps an ambiguous mention as text when undo returns to that draft", async () => {
    const { editor, submit, onEditAndRegenerate } = editWorkers("Build");
    const text = "Only summarize @Build";
    fireEvent.change(editor, { target: { value: text } });
    expect(submit.disabled).toBe(true);
    fireEvent.click(
      screen.getByRole("button", {
        name: enUS.inputBox.keepWorkerMentionsAsText,
      }),
    );
    fireEvent.change(editor, {
      target: { value: "Only summarize @Build please" },
    });
    fireEvent.input(editor, {
      target: { value: text },
      inputType: "historyUndo",
    });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(submit.disabled).toBe(false);
    await act(async () => fireEvent.click(submit));
    expect(onEditAndRegenerate).toHaveBeenCalledExactlyOnceWith(text, []);
  });

  it("restores the worker and submits it when undo restores the original draft", async () => {
    const { editor, submit, onEditAndRegenerate } = editWorkers();
    fireEvent.change(editor, { target: { value: "Review" } });
    expect(
      screen.queryByRole("button", { name: "Remove reference to Build" }),
    ).toBeNull();
    expect(submit.disabled).toBe(false);
    fireEvent.input(editor, {
      target: { value: "Review @Build" },
      inputType: "historyUndo",
    });
    expect(
      screen.getByRole("button", { name: "Remove reference to Build" }),
    ).toBeTruthy();
    expect(submit.disabled).toBe(false);
    await act(async () => fireEvent.click(submit));
    expect(onEditAndRegenerate).toHaveBeenCalledExactlyOnceWith(
      "Review @Build",
      [
        {
          task_id: "task-1",
          title: "Build",
          mention_spans: [{ start: 7, end: 13 }],
        },
      ],
    );
  });

  it("keeps explicit removal on undo and restores future undo only after reselecting", async () => {
    const { editor, submit, onEditAndRegenerate } = editWorkers();
    const editAndUndo = () => {
      fireEvent.change(editor, { target: { value: "Review" } });
      fireEvent.input(editor, {
        target: { value: "Review @Build" },
        inputType: "historyUndo",
      });
    };
    fireEvent.click(
      screen.getByRole("button", { name: "Remove reference to Build" }),
    );
    editAndUndo();
    expect(
      screen.queryByRole("button", { name: "Remove reference to Build" }),
    ).toBeNull();
    expect(submit.disabled).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Reference Build" }));
    editAndUndo();
    expect(
      screen.getByRole("button", { name: "Remove reference to Build" }),
    ).toBeTruthy();
    expect(submit.disabled).toBe(false);
    fireEvent.change(editor, { target: { value: "Please review @Build" } });
    await act(async () => fireEvent.click(submit));
    expect(onEditAndRegenerate).toHaveBeenCalledExactlyOnceWith(
      "Please review @Build",
      [
        {
          task_id: "task-1",
          title: "Build",
          mention_spans: [{ start: 14, end: 20 }],
        },
      ],
    );
  });

  it("can remove both chips and submit an explicit empty list without changing the text", async () => {
    const { submit, onEditAndRegenerate } = editWorkers("Build");
    fireEvent.click(
      screen.getByRole("button", {
        name: "Remove reference to Build (task-1)",
      }),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: "Remove reference to Build (task-2)",
      }),
    );
    await act(async () => fireEvent.click(submit));
    expect(onEditAndRegenerate).toHaveBeenCalledExactlyOnceWith(
      "Compare @Build with @Build",
      [],
    );
  });
});

describe("MessageListItem worker reference chips", () => {
  const message: Message = {
    ...makeMessage("human"),
    additional_kwargs: {
      worker_references: [
        {
          task_id: "task",
          title: "Saved title",
          worker_thread_id: "coord-worker-task",
        },
        { task_id: "no-thread", title: "" },
      ],
    },
  };

  const row = (
    <MessageListItem
      message={message}
      threadId="parent"
      showCopyButton={false}
      isLoading={false}
    />
  );

  it.each([
    ["en-US", enUS, "Referenced workers", "Untitled"],
    ["zh-CN", zhCN, "引用的后台智能体", "未命名"],
  ] as const)(
    "renders localized chips with a fallback link and title (%s)",
    (locale, t, group, untitled) => {
      render(
        <I18nContext.Provider value={{ locale, setLocale: () => undefined, t }}>
          {row}
        </I18nContext.Provider>,
      );
      expect(screen.getByRole("group", { name: group })).toBe(
        screen.getByTestId("message-worker-references"),
      );
      expect(
        screen.getByRole("link", { name: "Saved title" }).getAttribute("href"),
      ).toBe("/workspace/chats/coord-worker-task");
      expect(screen.getByText(untitled).closest("a, button")).toBeNull();
    },
  );

  it("updates live titles and statuses and opens the same worker in every state", () => {
    const onOpen = rs.fn();
    function SelectedWorker() {
      return <output>{useWorkerPanel().selectedTaskId}</output>;
    }
    function tree(
      status: TaskSummary["task"]["status"],
      dotTitle: string,
      waiting = false,
    ) {
      const task: TaskSummary = {
        task: {
          id: "task",
          title: dotTitle,
          objective: "",
          parent_thread_id: "parent",
          parent_run_id: "run",
          updated_at: "2026-11-01T12:00:00Z",
          revision: 1,
          status,
        },
        assignment: null,
        execution: null,
        waiting_for_input: waiting,
        authorization_required: false,
      };
      return withI18n(
        <WorkerPanelProvider tasks={[task]} onOpen={onOpen}>
          {row}
          <SelectedWorker />
        </WorkerPanelProvider>,
      );
    }
    const view = render(tree("queued", "Queued worker"));
    const cases = [
      ["queued", "bg-blue-400"],
      ["running", "bg-blue-500"],
      ["running", "bg-amber-500", true],
      ["succeeded", "bg-emerald-500"],
      ["failed", "bg-destructive"],
      ["cancelling", "bg-amber-500"],
      ["cancelled", "bg-muted-foreground/55"],
    ] as const;
    for (const [index, [status, dotClass, waiting]] of cases.entries()) {
      const title = `Live title ${index}`;
      view.rerender(tree(status, title, waiting));
      const chip = screen.getByRole("button", { name: title });
      expect(
        chip.querySelector("span[aria-hidden]")?.classList.contains(dotClass),
      ).toBe(true);
      fireEvent.click(chip);
      expect(screen.getByRole("status").textContent).toBe("task");
      expect(onOpen).toHaveBeenCalledTimes(index + 1);
    }
  });
});
