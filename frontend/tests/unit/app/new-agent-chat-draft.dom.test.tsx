import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { PropsWithChildren } from "react";

import NewAgentPage from "@/app/workspace/agents/new/page";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";

// The setup chat uses the real prompt-input: a rejected send has to leave the
// typed text in the composer for a retry. The page suite next to this one mocks
// prompt-input wholesale, so it cannot see that behavior.

const mocks = rs.hoisted(() => ({
  getAgent: rs.fn(async () => null),
  checkAgentName: rs.fn(async () => ({ available: true })),
  sendMessage: rs.fn(),
  toastError: rs.fn(),
  onFinish: undefined as ((state: { messages: unknown[] }) => void) | undefined,
}));

rs.mock("next/navigation", () => ({ useRouter: () => ({ push: rs.fn() }) }));
rs.mock("sonner", () => ({
  toast: { error: mocks.toastError, success: rs.fn() },
}));
rs.mock("@/core/agents/api", () => ({
  ...rs.requireActual("@/core/agents/api"),
  getAgent: mocks.getAgent,
  checkAgentName: mocks.checkAgentName,
}));
rs.mock("@/core/threads/hooks", () => ({
  ...rs.requireActual("@/core/threads/hooks"),
  useThreadStream: (options: { onFinish: typeof mocks.onFinish }) => {
    mocks.onFinish = options.onFinish;
    return {
      thread: { isLoading: false, messages: [], values: {} },
      sendMessage: mocks.sendMessage,
    };
  },
}));
rs.mock("@/components/workspace/artifacts", () => ({
  ArtifactsProvider: ({ children }: PropsWithChildren) => <>{children}</>,
}));
rs.mock("@/components/workspace/messages", () => ({ MessageList: () => null }));
rs.mock("@/components/ui/dropdown-menu", () => ({
  DropdownMenu: ({ children }: PropsWithChildren) => <>{children}</>,
  DropdownMenuContent: ({ children }: PropsWithChildren) => <>{children}</>,
  DropdownMenuTrigger: ({ children }: PropsWithChildren) => <>{children}</>,
  DropdownMenuItem: ({
    children,
    onSelect,
  }: PropsWithChildren<{ onSelect: () => void }>) => (
    <button onClick={onSelect}>{children}</button>
  ),
}));

beforeEach(() => {
  mocks.getAgent.mockResolvedValue(null);
  mocks.checkAgentName.mockResolvedValue({ available: true });
});

afterEach(() => {
  cleanup();
  mocks.sendMessage.mockReset();
});

async function openSetupChat() {
  render(
    <I18nContext.Provider
      value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
    >
      <NewAgentPage />
    </I18nContext.Provider>,
  );
  fireEvent.change(
    screen.getByPlaceholderText(enUS.agents.nameStepPlaceholder),
    { target: { value: "researcher" } },
  );
  await act(async () => {
    fireEvent.click(
      screen.getByRole("button", { name: enUS.agents.nameStepContinue }),
    );
  });
}

function composerForm() {
  const textarea = screen.getByRole("textbox");
  const form = textarea.closest("form");
  if (!form) throw new Error("The setup chat has no form");
  return { textarea: textarea as HTMLTextAreaElement, form };
}

describe("agent setup chat composer", () => {
  it("keeps a rejected message's text for a retry", async () => {
    mocks.sendMessage.mockRejectedValue(new Error("HTTP 502"));
    await openSetupChat();
    // The chat step sends its bootstrap turn; the composer's send is what follows.
    mocks.sendMessage.mockClear();

    const { textarea, form } = composerForm();
    fireEvent.change(textarea, {
      target: { value: "Please adjust the agent" },
    });
    await act(async () => {
      fireEvent.submit(form);
    });

    expect(mocks.sendMessage).toHaveBeenCalledWith(
      expect.any(String),
      { text: "Please adjust the agent", files: [] },
      { agent_name: "researcher" },
    );
    expect(textarea.value).toBe("Please adjust the agent");
  });

  it("clears the message once the send is accepted", async () => {
    mocks.sendMessage.mockResolvedValue(undefined);
    await openSetupChat();
    mocks.sendMessage.mockClear();

    const { textarea, form } = composerForm();
    fireEvent.change(textarea, {
      target: { value: "Please adjust the agent" },
    });
    await act(async () => {
      fireEvent.submit(form);
    });

    expect(mocks.sendMessage).toHaveBeenCalledTimes(1);
    expect(textarea.value).toBe("");
  });
});
