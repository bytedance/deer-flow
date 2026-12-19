import { afterEach, describe, expect, it, rs } from "@rstest/core";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { FormEvent } from "react";

import {
  PromptInput,
  PromptInputProvider,
  PromptInputTextarea,
  type PromptInputMessage,
} from "@/components/ai-elements/prompt-input";

// The agent-setup composer (app/workspace/agents/new) submits through this
// component. A rejected send must keep its text: the page awaits the send, so
// the rejection has to reach the composer, and the provider is what keeps the
// textarea's text out of the immediate form reset.

afterEach(cleanup);

function Composer({
  onSubmit,
}: {
  onSubmit: (
    message: PromptInputMessage,
    event: FormEvent<HTMLFormElement>,
  ) => Promise<void>;
}) {
  return (
    <PromptInputProvider>
      <PromptInput onSubmit={onSubmit}>
        <PromptInputTextarea aria-label="Agent setup chat" />
      </PromptInput>
    </PromptInputProvider>
  );
}

async function typeAndSubmit(text: string) {
  const textarea = screen.getByRole("textbox");
  fireEvent.change(textarea, { target: { value: text } });
  const form = textarea.closest("form");
  if (!form) throw new Error("The composer has no form");
  await act(async () => {
    fireEvent.submit(form);
  });
  return textarea as HTMLTextAreaElement;
}

describe("agent-setup composer", () => {
  it("keeps the text of a rejected send for a retry", async () => {
    const onSubmit = rs.fn(async () => {
      throw new Error("502");
    });
    render(<Composer onSubmit={onSubmit} />);

    const textarea = await typeAndSubmit("Please adjust the agent");

    expect(onSubmit).toHaveBeenCalledWith(
      { text: "Please adjust the agent", files: [] },
      expect.anything(),
    );
    expect(textarea.value).toBe("Please adjust the agent");
  });

  it("clears the text once the send is accepted", async () => {
    const onSubmit = rs.fn(async () => undefined);
    render(<Composer onSubmit={onSubmit} />);

    const textarea = await typeAndSubmit("Please adjust the agent");

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(textarea.value).toBe("");
  });
});
