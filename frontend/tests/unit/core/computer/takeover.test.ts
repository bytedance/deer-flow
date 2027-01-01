import type { Message } from "@langchain/langgraph-sdk";
import { describe, expect, it } from "@rstest/core";

import {
  countComputerToolActivity,
  extractComputerTakeoverRequests,
  findComputerTakeoverOption,
} from "@/core/computer/takeover";

const takeoverPayload = {
  version: 1,
  kind: "human_input_request",
  source: "computer_takeover",
  request_id: "computer-takeover:call-1",
  tool_call_id: "call-1",
  title: "Desktop takeover requested",
  question: "Enter the MFA code",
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

function toolMessage(name: string, artifact?: unknown): Message {
  return {
    id: `${name}-result`,
    type: "tool",
    name,
    tool_call_id: "call-1",
    content: "ok",
    ...(artifact ? { artifact } : {}),
  } as Message;
}

describe("computer takeover helpers", () => {
  it("extracts takeover requests and ignores other human input sources", () => {
    const messages = [
      toolMessage("computer_request_takeover", {
        human_input: takeoverPayload,
      }),
      toolMessage("computer_request_takeover", {
        human_input: takeoverPayload,
      }),
      toolMessage("bash", {
        human_input: { ...takeoverPayload, source: "sandbox_network" },
      }),
    ];
    const requests = extractComputerTakeoverRequests(messages);
    expect(requests).toHaveLength(1);
    expect(requests[0]?.question).toBe("Enter the MFA code");
    expect(findComputerTakeoverOption(requests[0]!, "done")?.value).toBe(
      "I finished the manual step; continue.",
    );
    expect(findComputerTakeoverOption(requests[0]!, "cancel")?.id).toBe(
      "cancel",
    );
  });

  it("counts Computer Use tool calls and results only", () => {
    const messages = [
      {
        id: "ai-1",
        type: "ai",
        content: "",
        tool_calls: [
          { id: "c1", name: "computer_session_start", args: {} },
          { id: "c2", name: "web_search", args: {} },
        ],
      },
      toolMessage("computer_session_start"),
      toolMessage("web_search"),
      { id: "h1", type: "human", content: "hi" },
    ] as Message[];
    expect(countComputerToolActivity(messages)).toBe(2);
    expect(countComputerToolActivity([])).toBe(0);
  });

  it("counts valid desktop calls in JSON history alongside malformed entries", () => {
    const message = {
      type: "ai",
      content: "",
      tool_calls: JSON.stringify([
        { id: "c1", args: {} },
        { id: "c2", name: "computer_observe", args: {} },
        { id: "c3", name: "bash", args: {} },
      ]),
    } as unknown as Message;
    expect(countComputerToolActivity([message])).toBe(1);
  });
});
