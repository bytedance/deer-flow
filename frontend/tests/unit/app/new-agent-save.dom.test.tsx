import type { Message } from "@langchain/langgraph-sdk";
import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { ButtonHTMLAttributes, PropsWithChildren } from "react";

import NewAgentPage from "@/app/workspace/agents/new/page";
import type { Agent } from "@/core/agents";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";

const mocks = rs.hoisted(() => ({
  getAgent: rs.fn(),
  checkAgentName: rs.fn(),
  sendMessage: rs.fn(),
  pending: false,
  request: {
    request_id: "review-1",
    actions: [{ tool_name: "setup_agent", tool_call_id: "setup-1" }],
  },
  decisions: [{ option_id: "approve", tool_call_id: "setup-1" }],
  streamError: null as Error | null,
  running: false,
  submitHitlApproval: rs.fn(),
  toastError: rs.fn(),
  toastSuccess: rs.fn(),
  onFinish: undefined as ((state: { messages: Message[] }) => void) | undefined,
}));

rs.mock("next/navigation", () => ({ useRouter: () => ({ push: rs.fn() }) }));
rs.mock("sonner", () => ({
  toast: { error: mocks.toastError, success: mocks.toastSuccess },
}));
rs.mock("@/core/agents/api", () => ({
  ...rs.requireActual("@/core/agents/api"),
  getAgent: mocks.getAgent,
  checkAgentName: mocks.checkAgentName,
}));
rs.mock("@/core/threads/hooks", () => ({
  ...rs.requireActual("@/core/threads/hooks"),
  useThreadMetadata: () => ({ data: null, isLoading: false, isError: false }),
  useThreadStream: (options: { onFinish: typeof mocks.onFinish }) => {
    mocks.onFinish = options.onFinish;
    return {
      thread: {
        isLoading: mocks.running,
        error: mocks.streamError,
        messages: [],
        values: {},
      },
      sendMessage: mocks.sendMessage,
      submitHitlApproval: mocks.submitHitlApproval,
      hasPendingApproval: mocks.pending,
      approvalRequests: mocks.pending ? [mocks.request] : [],
    };
  },
}));
rs.mock("@/components/workspace/artifacts", () => ({
  ArtifactsProvider: ({ children }: PropsWithChildren) => <>{children}</>,
}));
const pendingRequest = {
  request_id: "review-1",
  actions: [{ tool_name: "setup_agent", tool_call_id: "setup-1" }],
};
const approval = [{ option_id: "approve", tool_call_id: "setup-1" }];
rs.mock("@/components/workspace/messages", () => ({
  MessageList: ({
    approvalRequests = [],
    onSubmitApproval,
  }: {
    approvalRequests?: (typeof pendingRequest)[];
    onSubmitApproval?: (
      request: typeof pendingRequest,
      responses: typeof approval,
    ) => Promise<boolean>;
  }) =>
    approvalRequests.map((request) => (
      <button
        key={request.request_id}
        onClick={() => void onSubmitApproval?.(request, mocks.decisions)}
      >
        Review draft
      </button>
    )),
}));
// Keep Save interactions accessible without depending on menu positioning.
rs.mock("@/components/ui/dropdown-menu", () => ({
  DropdownMenu: ({ children }: PropsWithChildren) => <>{children}</>,
  DropdownMenuContent: ({ children }: PropsWithChildren) => <>{children}</>,
  DropdownMenuTrigger: ({ children }: PropsWithChildren) => <>{children}</>,
  DropdownMenuItem: ({
    children,
    disabled,
    onSelect,
  }: PropsWithChildren<{
    disabled?: boolean;
    onSelect: () => void;
  }>) => (
    <button disabled={disabled} onClick={onSelect}>
      {children}
    </button>
  ),
}));
rs.mock("@/components/ai-elements/prompt-input", () => ({
  PromptInput: ({
    children,
    onSubmit,
  }: PropsWithChildren<{ onSubmit: (input: { text: string }) => void }>) => (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        onSubmit({ text: "Please adjust the agent" });
      }}
    >
      {children}
    </form>
  ),
  PromptInputTextarea: () => <textarea aria-label="Agent setup chat" />,
  PromptInputFooter: ({ children }: PropsWithChildren) => <>{children}</>,
  PromptInputSubmit: (props: ButtonHTMLAttributes<HTMLButtonElement>) => (
    <button {...props} type="submit">
      Send
    </button>
  ),
}));

const savedAgent: Agent = {
  name: "researcher",
  description: "Research assistant",
  model: null,
  tool_groups: null,
  skills: null,
};
let messages: Message[];

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

async function openSetup() {
  const wizardElement = () => (
    <I18nContext.Provider
      value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
    >
      <NewAgentPage />
    </I18nContext.Provider>
  );
  const view = render(wizardElement());
  fireEvent.change(
    screen.getByPlaceholderText(enUS.agents.nameStepPlaceholder),
    {
      target: { value: savedAgent.name },
    },
  );
  await act(async () => {
    fireEvent.click(
      screen.getByRole("button", { name: enUS.agents.nameStepContinue }),
    );
  });
  return { ...view, refresh: () => view.rerender(wizardElement()) };
}

async function save() {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: enUS.agents.save }));
  });
}

async function finish(
  status: "success" | "error" | "pending",
  id = `setup-${messages.length}`,
) {
  messages.push({
    type: "ai",
    content: "",
    tool_calls: [{ id, name: "setup_agent", args: {} }],
  } as Message);
  if (status !== "pending") {
    messages.push({
      type: "tool",
      content: status,
      name: "setup_agent",
      tool_call_id: id,
      status,
    } as Message);
  }
  await act(async () => {
    mocks.onFinish!({ messages: [...messages] });
  });
}

async function subsequentSetupError() {
  await act(async () => {
    fireEvent.submit(
      screen
        .getByRole("textbox", { name: "Agent setup chat" })
        .closest("form")!,
    );
  });
  await finish("error");
}

async function exhaustRead(read: ReturnType<typeof deferred<Agent>>) {
  await act(async () => {
    read.reject(new Error("not visible yet"));
  });
  await act(() => rs.advanceTimersByTimeAsync(4_000));
}

beforeEach(() => {
  rs.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  mocks.getAgent.mockReset().mockRejectedValue(new Error("not visible yet"));
  mocks.checkAgentName.mockReset().mockResolvedValue({ available: true });
  mocks.sendMessage.mockReset().mockResolvedValue(undefined);
  mocks.toastError.mockReset();
  mocks.toastSuccess.mockReset();
  mocks.onFinish = undefined;
  mocks.pending = false;
  mocks.request = pendingRequest;
  mocks.decisions = approval;
  mocks.running = false;
  mocks.streamError = null;
  mocks.submitHitlApproval.mockReset().mockResolvedValue(true);
  messages = [];
});

afterEach(() => {
  cleanup();
  rs.useRealTimers();
});

describe("New-Agent Save read-back ownership", () => {
  it("routes the pending setup decision to the existing thread without a second save command", async () => {
    mocks.pending = true;
    await openSetup();
    const initialSends = mocks.sendMessage.mock.calls.length;
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Review draft" }));
    });
    expect(mocks.submitHitlApproval).toHaveBeenCalledWith(
      mocks.sendMessage.mock.calls[0]![0],
      pendingRequest,
      approval,
    );
    expect(mocks.sendMessage).toHaveBeenCalledTimes(initialSends);
    mocks.getAgent.mockResolvedValueOnce(savedAgent);
    await finish("success", "setup-1");
    expect(screen.getByText(enUS.agents.agentCreated)).toBeTruthy();
  });

  it.each([
    ["approve", "reject", "success", "error", true],
    ["reject", "edit", "error", "success", true],
    ["approve", "reject", "error", "success", false],
    ["approve", "reject", "pending", "success", false],
    ["reject", "reject", "error", "error", false],
    ["approve", "approve", "success", "error", true],
  ] as const)(
    "matches only reviewed setup calls (%s/%s; results %s/%s)",
    async (first, second, firstResult, secondResult, created) => {
      mocks.pending = true;
      const actions = ["setup-a", "setup-b"].map((id) => ({
        tool_name: "setup_agent",
        tool_call_id: id,
      }));
      mocks.request = { request_id: "mixed-review", actions };
      mocks.decisions = [first, second].map((option_id, i) => ({
        option_id,
        tool_call_id: actions[i]!.tool_call_id,
      }));
      const view = await openSetup();
      const sends = mocks.sendMessage.mock.calls.length;
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Review draft" }));
      });
      mocks.pending = false;
      view.refresh();
      mocks.getAgent.mockResolvedValue(savedAgent);
      const batch: Message[] = [
        {
          type: "ai",
          content: "",
          tool_calls: actions.map((a) => ({
            name: a.tool_name,
            id: a.tool_call_id,
            args: {},
          })),
        } as Message,
        ...[firstResult, secondResult].flatMap((status, i) =>
          status === "pending"
            ? []
            : [
                {
                  type: "tool",
                  name: "setup_agent",
                  tool_call_id: actions[i]!.tool_call_id,
                  content: status,
                  status,
                } as Message,
              ],
        ),
      ];
      await act(async () => mocks.onFinish!({ messages: batch }));
      expect(Boolean(screen.queryByText(enUS.agents.agentCreated))).toBe(
        created,
      );
      expect(mocks.getAgent).toHaveBeenCalledTimes(created ? 1 : 0);
      expect(mocks.sendMessage).toHaveBeenCalledTimes(sends);
      expect(mocks.submitHitlApproval).toHaveBeenCalledTimes(1);
      if (created) {
        expect(mocks.toastError).not.toHaveBeenCalled();
        expect(
          screen
            .getByRole("button", { name: enUS.agents.save })
            .hasAttribute("disabled"),
        ).toBe(true);
      }
    },
  );

  it("owns the approved call before its submission promise settles, and reads it back once", async () => {
    mocks.pending = true;
    const accepted = deferred<boolean>();
    mocks.submitHitlApproval.mockReturnValueOnce(accepted.promise);
    const view = await openSetup();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Review draft" }));
      fireEvent.click(screen.getByRole("button", { name: "Review draft" }));
    });
    expect(mocks.submitHitlApproval).toHaveBeenCalledTimes(1);
    mocks.pending = false;
    view.refresh();
    const read = deferred<Agent>();
    mocks.getAgent.mockReturnValueOnce(read.promise);
    await finish("success", "setup-1");
    await act(async () => mocks.onFinish!({ messages }));
    await act(async () => accepted.resolve(true));
    expect(mocks.getAgent).toHaveBeenCalledTimes(1);
    await act(async () => read.resolve(savedAgent));
    expect(screen.getByText(enUS.agents.agentCreated)).toBeTruthy();
  });

  it.each(["written", "absent"] as const)(
    "reconciles an accepted save after terminal stream failure (agent %s)",
    async (outcome) => {
      mocks.pending = true;
      const view = await openSetup();
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Review draft" }));
      });
      expect(mocks.submitHitlApproval).toHaveBeenCalledTimes(1);
      mocks.running = true;
      mocks.streamError = new Error("resume failed after onCreated");
      view.refresh();
      mocks.pending = false;
      view.refresh();
      expect(mocks.getAgent).not.toHaveBeenCalled();
      if (outcome === "written")
        mocks.getAgent.mockResolvedValueOnce(savedAgent);
      mocks.running = false;
      await act(async () => view.refresh());
      expect(mocks.getAgent).toHaveBeenCalledTimes(1);
      if (outcome === "written") {
        expect(screen.getByText(enUS.agents.agentCreated)).toBeTruthy();
      } else {
        await act(() => rs.advanceTimersByTimeAsync(4_000));
        expect(
          screen
            .getByRole("button", { name: enUS.agents.save })
            .hasAttribute("disabled"),
        ).toBe(false);
      }
      expect(mocks.submitHitlApproval).toHaveBeenCalledTimes(1);
    },
  );

  it.each(["missing", "found"] as const)(
    "ignores an older %s read-back while a newer Save is requested",
    async (outcome) => {
      const oldRead = deferred<Agent>();
      mocks.getAgent.mockReturnValueOnce(oldRead.promise);
      await openSetup();
      await save();
      await finish("success");
      expect(mocks.getAgent).toHaveBeenCalledTimes(1);
      await subsequentSetupError();
      await save();
      mocks.toastError.mockClear();

      if (outcome === "found") {
        await act(async () => {
          oldRead.resolve(savedAgent);
        });
      } else {
        await exhaustRead(oldRead);
      }

      expect(screen.queryByText(enUS.agents.agentCreated)).toBeNull();
      expect(
        screen
          .getByRole("button", { name: enUS.agents.saving })
          .hasAttribute("disabled"),
      ).toBe(true);
      expect(mocks.toastError).not.toHaveBeenCalled();
      const readsBeforeLatestFinish = mocks.getAgent.mock.calls.length;
      mocks.getAgent.mockResolvedValueOnce(savedAgent);
      await finish("success");
      expect(mocks.getAgent).toHaveBeenCalledTimes(readsBeforeLatestFinish + 1);
      expect(screen.getByText(enUS.agents.agentCreated)).toBeTruthy();
    },
  );

  it("does not confirm an old read after a newer setup error restores Save", async () => {
    const oldRead = deferred<Agent>();
    mocks.getAgent.mockReturnValueOnce(oldRead.promise);
    await openSetup();
    await save();
    await finish("success");
    await subsequentSetupError();
    await act(async () => {
      oldRead.resolve(savedAgent);
    });
    expect(screen.queryByText(enUS.agents.agentCreated)).toBeNull();
    expect(
      screen
        .getByRole("button", { name: enUS.agents.save })
        .hasAttribute("disabled"),
    ).toBe(false);
  });

  it("ignores an older read failure after a newer read confirms creation", async () => {
    const oldRead = deferred<Agent>();
    mocks.getAgent.mockReturnValueOnce(oldRead.promise);
    await openSetup();
    await save();
    await finish("success");
    // Another chat completion starts a second read while Save is still requested.
    mocks.getAgent.mockResolvedValueOnce(savedAgent);
    await finish("success");
    expect(screen.getByText(enUS.agents.agentCreated)).toBeTruthy();
    mocks.toastError.mockClear();
    await exhaustRead(oldRead);
    expect(screen.getByText(enUS.agents.agentCreated)).toBeTruthy();
    expect(mocks.toastError).not.toHaveBeenCalled();
  });

  it("ignores read-back exhaustion after the page unmounts", async () => {
    const oldRead = deferred<Agent>();
    mocks.getAgent.mockReturnValueOnce(oldRead.promise);
    const view = await openSetup();
    await save();
    await finish("success");
    view.unmount();
    await exhaustRead(oldRead);
    expect(mocks.toastError).not.toHaveBeenCalled();
  });

  it("restores Save after current read-back exhaustion and confirms a retry", async () => {
    await openSetup();
    await save();
    await finish("success");
    await act(() => rs.advanceTimersByTimeAsync(4_000));
    expect(mocks.getAgent).toHaveBeenCalledTimes(5);
    expect(mocks.toastError).toHaveBeenCalledWith(
      enUS.agents.agentCreatedPendingRefresh,
    );
    expect(
      screen
        .getByRole("button", { name: enUS.agents.save })
        .hasAttribute("disabled"),
    ).toBe(false);
    mocks.getAgent.mockResolvedValueOnce(savedAgent);
    await save();
    await finish("success");
    expect(screen.getByText(enUS.agents.agentCreated)).toBeTruthy();
  });

  it.each(["rejected", "resolved"] as const)(
    "ignores a superseded Save send that later %s",
    async (outcome) => {
      const oldSend = deferred<void>();
      const oldRead = deferred<Agent>();
      await openSetup();
      mocks.sendMessage.mockReturnValueOnce(oldSend.promise);
      mocks.getAgent.mockReturnValueOnce(oldRead.promise);
      await save();
      await finish("success");
      await subsequentSetupError();
      await save();
      mocks.toastError.mockClear();
      mocks.toastSuccess.mockClear();
      await act(async () => {
        if (outcome === "rejected")
          oldSend.reject(new Error("old send failed"));
        else oldSend.resolve();
      });
      expect(
        screen
          .getByRole("button", { name: enUS.agents.saving })
          .hasAttribute("disabled"),
      ).toBe(true);
      expect(mocks.toastError).not.toHaveBeenCalled();
      expect(mocks.toastSuccess).not.toHaveBeenCalled();
      mocks.getAgent.mockResolvedValueOnce(savedAgent);
      await finish("success");
      expect(screen.getByText(enUS.agents.agentCreated)).toBeTruthy();
      await act(async () => {
        oldRead.resolve(savedAgent);
      });
    },
  );

  it("restores Save and reports a current send failure", async () => {
    await openSetup();
    mocks.sendMessage.mockRejectedValueOnce(new Error("save send failed"));
    await save();
    expect(mocks.toastError).toHaveBeenCalledWith("save send failed");
    expect(
      screen
        .getByRole("button", { name: enUS.agents.save })
        .hasAttribute("disabled"),
    ).toBe(false);
    expect(mocks.getAgent).not.toHaveBeenCalled();
  });
});
