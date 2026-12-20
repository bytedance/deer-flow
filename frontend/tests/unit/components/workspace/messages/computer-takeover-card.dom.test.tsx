import type { Message } from "@langchain/langgraph-sdk";
import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { ReactNode } from "react";

const mocks = rs.hoisted(() => ({
  view: null as unknown,
  heldByYou: false,
}));

rs.mock("@/components/workspace/computer/context", () => ({
  ComputerViewProvider: ({ children }: { children: ReactNode }) => children,
  useMaybeComputerView: () => mocks.view,
  useComputerHeldByYou: () => mocks.heldByYou,
}));
rs.mock("@/components/ai-elements/conversation", () => ({
  ConversationScrollButton: () => <button data-testid="scroll-to-bottom" />,
  Conversation: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  ConversationContent: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
}));
rs.mock("@/components/workspace/messages/virtual-message-list", () => ({
  VirtualMessageList: ({
    groups,
    renderGroup,
  }: {
    groups: { id?: string }[];
    renderGroup: (group: unknown, index: number) => ReactNode;
  }) => (
    <div>
      {groups.map((group, index) => (
        <div key={group.id ?? index}>{renderGroup(group, index)}</div>
      ))}
    </div>
  ),
}));
rs.mock("@/components/workspace/messages/message-list-item", () => ({
  MessageListItem: () => null,
}));
rs.mock("@/components/workspace/messages/message-group", () => ({
  MessageGroup: () => null,
  getMessageGroupReasoningMessage: () => undefined,
}));

import { LatestBrowserFrameBuffer } from "@/components/workspace/browser-view/frame-buffer";
import type { ComputerViewContextValue } from "@/components/workspace/computer/context";
import { ComputerTakeoverCard } from "@/components/workspace/messages/computer-takeover-card";
import { MessageList } from "@/components/workspace/messages/message-list";
import {
  initialComputerStreamState,
  type ComputerStreamState,
} from "@/core/computer/stream-state";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import type {
  HumanInputRequest,
  HumanInputResponse,
} from "@/core/messages/human-input";

const request: HumanInputRequest = {
  version: 1,
  kind: "human_input_request",
  source: "computer_takeover",
  request_id: "computer-takeover:call-1",
  tool_call_id: "call-1",
  title: "Desktop takeover requested",
  question: "Enter the MFA code from your phone",
  context:
    "Take control of the desktop, finish the step, release control, then choose Done.",
  input_mode: "single_choice",
  options: [
    {
      id: "done",
      label: "Done",
      value: "I finished the manual step; continue.",
    },
    { id: "cancel", label: "Cancel", value: "Cancel the desktop task." },
  ],
};

function fakeView(
  overrides: {
    stream?: Partial<ComputerStreamState>;
    session?: Partial<NonNullable<ComputerViewContextValue["session"]>> | null;
    liveAvailable?: boolean;
  } = {},
) {
  const calls: string[] = [];
  const view = {
    threadId: "thread-1",
    session:
      overrides.session === null
        ? null
        : {
            active: true,
            backend: "remote_cua",
            scope: "full",
            controller: "idle",
            leaseExpiresInSeconds: 600,
            streamAvailable: true,
            takeoverRequested: true,
            takeoverReason: request.question,
            ...overrides.session,
          },
    sessionUpdatedAt: Date.now(),
    liveAvailable: overrides.liveAvailable ?? true,
    stream: {
      state: {
        ...initialComputerStreamState,
        status: "open",
        controller: "idle",
        humanInput: true,
        ...overrides.stream,
      },
      retrying: false,
      frames: new LatestBrowserFrameBuffer(),
      sendInput: rs.fn(() => true),
      requestTakeover: rs.fn(() => true),
      release: rs.fn(),
      reconnect: rs.fn(),
      dismissRejection: rs.fn(),
    },
    expanded: true,
    setExpanded: rs.fn(),
    showPanel: rs.fn(),
    requestTakeover: rs.fn(() => calls.push("takeover")),
    release: rs.fn(async () => {
      calls.push("release");
      return true;
    }),
    registerPanel: rs.fn(),
    endSession: rs.fn(async () => true),
    ending: false,
  };
  return { view, calls };
}

function withI18n(children: ReactNode) {
  return (
    <I18nContext.Provider
      value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
    >
      {children}
    </I18nContext.Provider>
  );
}

beforeEach(() => {
  mocks.view = null;
  mocks.heldByYou = false;
});

afterEach(() => {
  cleanup();
  rs.restoreAllMocks();
});

describe("ComputerTakeoverCard", () => {
  it("answers Done through the human input submit path", async () => {
    const { view } = fakeView();
    mocks.view = view;
    const onSubmit = rs.fn(async (_response: HumanInputResponse) => true);
    render(
      withI18n(<ComputerTakeoverCard request={request} onSubmit={onSubmit} />),
    );

    expect(
      screen.getByText("Enter the MFA code from your phone"),
    ).not.toBeNull();
    expect(screen.getByTestId("computer-takeover-note").textContent).toBe(
      enUS.computerUse.takeover.instructions,
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Done" }));
    });
    expect(onSubmit).toHaveBeenCalledWith({
      version: 1,
      kind: "human_input_response",
      source: "computer_takeover",
      request_id: "computer-takeover:call-1",
      response_kind: "option",
      option_id: "done",
      value: "I finished the manual step; continue.",
    });
    expect(view.release).toHaveBeenCalledTimes(1);
  });

  it("returns control before answering, so the agent can observe again", async () => {
    const { view, calls } = fakeView({
      stream: { controller: "human", you: true },
    });
    mocks.view = view;
    const onSubmit = rs.fn(async () => {
      calls.push("submit");
      return true;
    });
    render(
      withI18n(<ComputerTakeoverCard request={request} onSubmit={onSubmit} />),
    );

    expect(screen.getByTestId("computer-takeover-note").textContent).toBe(
      enUS.computerUse.takeover.youHaveControl,
    );
    expect(screen.queryByRole("button", { name: "Take over" })).toBeNull();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    });
    expect(calls).toEqual(["release", "submit"]);
    expect(onSubmit.mock.calls[0]).toEqual([
      expect.objectContaining({ option_id: "cancel" }),
    ]);
  });

  it("keeps the answer available if release cannot be confirmed", async () => {
    const { view } = fakeView({ stream: { controller: "human", you: true } });
    view.release.mockResolvedValueOnce(false);
    mocks.view = view;
    const onSubmit = rs.fn();
    render(
      withI18n(<ComputerTakeoverCard request={request} onSubmit={onSubmit} />),
    );
    const done = screen.getByRole("button", { name: "Done" });
    await act(async () => {
      fireEvent.click(done);
    });
    expect(onSubmit).not.toHaveBeenCalled();
    expect(
      screen.getByText(enUS.computerUse.takeover.releaseFailed),
    ).toBeDefined();
    await act(async () => {
      fireEvent.click(done);
    });
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it("drives takeover and release through the shared live view", () => {
    const { view } = fakeView();
    mocks.view = view;
    const { rerender } = render(
      withI18n(<ComputerTakeoverCard request={request} onSubmit={rs.fn()} />),
    );
    fireEvent.click(screen.getByRole("button", { name: "Take over" }));
    expect(view.requestTakeover).toHaveBeenCalledTimes(1);

    mocks.view = fakeView({ stream: { controller: "human", you: true } }).view;
    rerender(
      withI18n(<ComputerTakeoverCard request={request} onSubmit={rs.fn()} />),
    );
    fireEvent.click(screen.getByRole("button", { name: "Release" }));
    expect(
      (mocks.view as ReturnType<typeof fakeView>["view"]).release,
    ).toHaveBeenCalledTimes(1);
  });

  it("offers no takeover while the agent or a pending request holds the desktop", () => {
    mocks.view = fakeView({ stream: { takeoverPending: true } }).view;
    render(
      withI18n(<ComputerTakeoverCard request={request} onSubmit={rs.fn()} />),
    );
    expect(
      screen
        .getByRole("button", { name: "Take over" })
        .hasAttribute("disabled"),
    ).toBe(true);
  });

  it("degrades to host instructions when the live view is unavailable", () => {
    mocks.view = fakeView({
      liveAvailable: false,
      session: { backend: "local_cua_driver", streamAvailable: false },
    }).view;
    render(
      withI18n(<ComputerTakeoverCard request={request} onSubmit={rs.fn()} />),
    );
    expect(screen.queryByRole("button", { name: "Take over" })).toBeNull();
    expect(screen.getByTestId("computer-takeover-note").textContent).toBe(
      enUS.computerUse.takeover.instructionsUnavailable,
    );
    expect(
      screen.getByRole("button", { name: "Done" }).hasAttribute("disabled"),
    ).toBe(false);
  });

  it("does not send the user to the host for a remote desktop without a stream", () => {
    mocks.view = fakeView({
      liveAvailable: false,
      session: { backend: "remote_cua", streamAvailable: false },
    }).view;
    render(
      withI18n(<ComputerTakeoverCard request={request} onSubmit={rs.fn()} />),
    );
    expect(screen.queryByRole("button", { name: "Take over" })).toBeNull();
    expect(screen.getByTestId("computer-takeover-note").textContent).toBe(
      enUS.computerUse.takeover.instructionsStreamDisabled,
    );
    expect(
      screen.getByRole("button", { name: "Cancel" }).hasAttribute("disabled"),
    ).toBe(false);
  });

  it("hides takeover for a view-only desktop", () => {
    mocks.view = fakeView({ stream: { humanInput: false } }).view;
    render(
      withI18n(<ComputerTakeoverCard request={request} onSubmit={rs.fn()} />),
    );
    expect(screen.queryByRole("button", { name: "Take over" })).toBeNull();
  });

  it("tells the user when the session is gone and still accepts an answer", () => {
    mocks.view = fakeView({
      liveAvailable: false,
      session: { active: false },
    }).view;
    render(
      withI18n(<ComputerTakeoverCard request={request} onSubmit={rs.fn()} />),
    );
    expect(screen.getByTestId("computer-takeover-note").textContent).toBe(
      enUS.computerUse.takeover.sessionInactive,
    );
  });

  it("shows the answer and no controls once answered", () => {
    mocks.view = fakeView().view;
    render(
      withI18n(
        <ComputerTakeoverCard
          answeredResponse={{
            version: 1,
            kind: "human_input_response",
            source: "computer_takeover",
            request_id: request.request_id,
            response_kind: "option",
            option_id: "done",
            value: "I finished the manual step; continue.",
          }}
          request={request}
          onSubmit={rs.fn()}
        />,
      ),
    );
    expect(
      screen.getByText(enUS.computerUse.takeover.answeredDone),
    ).not.toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("disables every control while closed to input", () => {
    mocks.view = fakeView().view;
    render(
      withI18n(
        <ComputerTakeoverCard disabled request={request} onSubmit={rs.fn()} />,
      ),
    );
    for (const name of ["Take over", "Cancel", "Done"]) {
      expect(
        screen.getByRole("button", { name }).hasAttribute("disabled"),
      ).toBe(true);
    }
  });
});

describe("MessageList computer takeover", () => {
  const messages: Message[] = [
    { id: "human-1", type: "human", content: "Read my inbox" },
    {
      id: "ai-1",
      type: "ai",
      content: "",
      tool_calls: [
        {
          id: "call-1",
          name: "computer_request_takeover",
          args: { reason: request.question },
        },
      ],
    },
    {
      id: request.request_id,
      type: "tool",
      name: "computer_request_takeover",
      tool_call_id: "call-1",
      content: "Waiting for the user to take control of the desktop.",
      artifact: { human_input: request },
    } as Message,
  ];

  function list(
    onSubmitHumanInput: (
      request: HumanInputRequest,
      response: HumanInputResponse,
    ) => Promise<boolean>,
  ) {
    return withI18n(
      <MessageList
        threadId="thread-1"
        onSubmitHumanInput={onSubmitHumanInput}
        thread={
          {
            messages,
            isLoading: false,
            isThreadLoading: false,
            values: {},
            getMessagesMetadata: () => undefined,
          } as unknown as React.ComponentProps<typeof MessageList>["thread"]
        }
      />,
    );
  }

  it("renders the takeover card from its processing group and resumes on Done", async () => {
    mocks.view = fakeView().view;
    const onSubmitHumanInput = rs.fn(async () => true);
    render(list(onSubmitHumanInput));

    expect(screen.getAllByTestId("computer-takeover-card")).toHaveLength(1);
    expect(screen.queryByTestId("human-input-card")).toBeNull();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Done" }));
    });
    expect(onSubmitHumanInput).toHaveBeenCalledWith(
      request,
      expect.objectContaining({
        source: "computer_takeover",
        request_id: request.request_id,
        option_id: "done",
      }),
    );
  });

  it("hides the scroll-to-bottom button while this browser holds the desktop", () => {
    mocks.view = fakeView().view;
    const { rerender } = render(list(rs.fn(async () => true)));
    expect(screen.queryByTestId("scroll-to-bottom")).not.toBeNull();

    // It would sit on the live frame and take clicks meant for the desktop.
    mocks.heldByYou = true;
    rerender(list(rs.fn(async () => true)));
    expect(screen.queryByTestId("scroll-to-bottom")).toBeNull();
  });
});
