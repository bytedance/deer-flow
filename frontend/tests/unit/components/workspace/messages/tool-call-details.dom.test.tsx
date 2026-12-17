import type { Message } from "@langchain/langgraph-sdk";
import { afterEach, describe, expect, it, rs } from "@rstest/core";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";

import { MessageGroup } from "@/components/workspace/messages/message-group";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { getMessageGroups } from "@/core/messages/utils";
import {
  buildVisibleHistoryMessages,
  flattenThreadHistoryPages,
  parseThreadMessagesPageResponse,
} from "@/core/threads/hooks";
import type { ArtifactEntry } from "@/core/threads/types";

import { FlipDisplay as StaticFlipDisplay } from "../../../helpers/flip-display";

rs.mock("@/components/workspace/flip-display", () => ({
  FlipDisplay: (props: Parameters<typeof StaticFlipDisplay>[0]) => (
    <StaticFlipDisplay {...props} />
  ),
}));

rs.mock("@/components/workspace/artifacts", () => ({
  useArtifacts: () => ({ setOpen: () => undefined, select: () => undefined }),
}));
afterEach(() => {
  cleanup();
  rs.restoreAllMocks();
});

const call: Message = {
  type: "ai",
  id: "ai",
  content: "",
  tool_calls: [
    { id: "call-1", name: "mcp_lookup", args: { query: "example" } },
  ],
};
function tool(
  content: string,
  status: "success" | "error" = "success",
): Message {
  return {
    type: "tool",
    id: `tool-${content}`,
    tool_call_id: "call-1",
    content,
    status,
  };
}
function group(
  messages: Message[],
  debug = true,
  toolArtifacts?: ArtifactEntry[],
) {
  return (
    <I18nContext.Provider
      value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
    >
      <MessageGroup
        messages={messages}
        showTokenDebugSummaries={debug}
        toolArtifacts={toolArtifacts}
      />
    </I18nContext.Provider>
  );
}
function expand() {
  fireEvent.click(
    screen.getByRole("button", { name: "Tool details: mcp_lookup (call-1)" }),
  );
}

describe("generic tool details", () => {
  it("updates artifact badges with unchanged messages while retaining Debug details", () => {
    const messages = [call, tool("report ready")];
    const { rerender } = render(group(messages));
    expect(screen.queryByText("art_12345678")).toBeNull();
    const artifact: ArtifactEntry = {
      handle: "art_12345678",
      tool_name: "mcp_lookup",
      tool_call_id: "call-1",
      call_index: 0,
      artifact_type: "file",
      display_name: "report.csv",
      real_ref: "/mnt/user-data/outputs/report.csv",
    };
    rerender(group(messages, true, [artifact]));
    expect(screen.getByText("art_12345678")).toBeTruthy();
    expect(screen.getByText("report.csv")).toBeTruthy();
    expand();
    expect(
      screen.getByRole("region", { name: "Result" }).textContent,
    ).toContain("report ready");
    rerender(group(messages, true, []));
    expect(screen.queryByText("art_12345678")).toBeNull();
  });

  it("distinguishes multiple calls even when they use the same tool", () => {
    render(
      group([
        {
          ...call,
          tool_calls: [
            { id: "call-1", name: "mcp_lookup", args: {} },
            { id: "call-2", name: "mcp_lookup", args: {} },
          ],
        } as Message,
        tool("first call failed", "error"),
      ]),
    );
    fireEvent.click(screen.getByRole("button", { name: "1 more step" }));
    expect(screen.getAllByText("Failed", { exact: true })).toHaveLength(1);
    fireEvent.click(
      screen.getByRole("button", { name: "Tool details: mcp_lookup (call-2)" }),
    );
    expect(
      screen.getByRole("region", { name: "Call ID" }).textContent,
    ).toContain("call-2");
    expect(
      screen
        .getByRole("button", { name: "Tool details: mcp_lookup (call-1)" })
        .getAttribute("aria-expanded"),
    ).toBe("false");
  });
  it("copies through the DOM fallback without navigator.clipboard and resets feedback", async () => {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: undefined,
    });
    const execCommand = rs.fn().mockImplementation(() => {
      expect(document.querySelector("textarea")?.value).toBe("fallback result");
      return true;
    });
    Object.defineProperty(document, "execCommand", {
      configurable: true,
      value: execCommand,
    });
    render(group([call, tool("fallback result")]));
    expand();
    const result = screen.getByRole("region", { name: "Result" });
    fireEvent.click(within(result).getByRole("button"));
    await waitFor(() =>
      expect(within(result).getByRole("status").textContent).toBe(
        enUS.clipboard.copiedToClipboard,
      ),
    );
    expect(execCommand).toHaveBeenCalledWith("copy");
    await waitFor(
      () => expect(within(result).getByRole("status").textContent).toBe(""),
      { timeout: 3000 },
    );
    Reflect.deleteProperty(document, "execCommand");
  });
  it("uses Debug without token statistics and does no payload work while collapsed", () => {
    const args = {
      get query() {
        throw new Error("collapsed payload was read");
      },
    };
    const messages: Message[] = [
      {
        ...call,
        tool_calls: [{ id: "call-1", name: "mcp_lookup", args }],
      } as Message,
    ];
    const { rerender } = render(group(messages, false));
    expect(
      screen.queryByRole("button", {
        name: "Tool details: mcp_lookup (call-1)",
      }),
    ).toBeNull();
    rerender(group(messages));
    expect(
      screen
        .getByRole("button", { name: "Tool details: mcp_lookup (call-1)" })
        .getAttribute("aria-expanded"),
    ).toBe("false");
    expect(screen.queryByRole("region", { name: "Input" })).toBeNull();
  });
  it("matches the first nonempty result and its error status by call ID", () => {
    render(
      group([
        tool(""),
        {
          ...tool('{"reason":"denied"}'),
          additional_kwargs: { deerflow_tool_meta: { status: "error" } },
        } as Message,
        call,
        tool("later result"),
      ]),
    );
    expand();
    expect(screen.getByRole("region", { name: "Error" }).textContent).toContain(
      "denied",
    );
    expect(
      screen.getByRole("region", { name: "Call ID" }).textContent,
    ).toContain("call-1");
    expect(screen.queryByText("later result")).toBeNull();
  });
  it("distinguishes missing, empty and falsy results during updates", () => {
    const { rerender } = render(group([call]));
    expand();
    expect(screen.getByText("No result received")).toBeTruthy();
    rerender(group([call, tool("")]));
    expect(screen.getByText("Empty result")).toBeTruthy();
    for (const content of ["null", "false", "0"]) {
      rerender(group([call, tool(content)]));
      expect(
        screen.getByRole("region", { name: "Result" }).querySelector("pre")
          ?.textContent,
      ).toBe(content);
    }
  });
  it("copies exactly the bounded preview and reports clipboard failures", async () => {
    const writeText = rs.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    render(group([call, tool("x".repeat(20000))]));
    expand();
    const result = screen.getByRole("region", { name: "Result" });
    expect(within(result).getByText(enUS.toolCalls.truncated)).toBeTruthy();
    fireEvent.click(within(result).getByRole("button"));
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith(
        result.querySelector("pre")?.textContent,
      ),
    );
    writeText.mockRejectedValue(new Error("denied"));
    fireEvent.click(within(result).getByRole("button"));
    await waitFor(() =>
      expect(within(result).getByRole("status").textContent).toBe(
        enUS.clipboard.failedToCopyToClipboard,
      ),
    );
  });
  it("keeps specialized tools unchanged and resets disclosure when Debug is disabled", () => {
    const { rerender } = render(group([call, tool("hello")]));
    expand();
    rerender(group([call], false));
    expect(screen.queryByRole("region", { name: "Input" })).toBeNull();
    rerender(group([call]));
    expect(
      screen
        .getByRole("button", { name: "Tool details: mcp_lookup (call-1)" })
        .getAttribute("aria-expanded"),
    ).toBe("false");
    rerender(
      group([
        {
          ...call,
          tool_calls: [
            { id: "call-1", name: "web_search", args: { query: "example" } },
          ],
        } as Message,
      ]),
    );
    expect(
      screen.queryByRole("button", {
        name: "Tool details: mcp_lookup (call-1)",
      }),
    ).toBeNull();
  });
});

it.each(["bash", "read_file", "mcp_lookup"])(
  "shows explicit %s failures without adding normal-mode details",
  (name) => {
    const invocation = {
      ...call,
      tool_calls: [
        {
          id: "call-1",
          name,
          args: {
            description: "Requested operation",
            path: "/mnt/user-data/workspace/input.txt",
          },
        },
      ],
    } as Message;
    const { rerender } = render(
      group(
        [
          invocation,
          {
            ...tool("provider denied"),
            additional_kwargs: { deerflow_tool_meta: { status: "error" } },
          } as Message,
        ],
        false,
      ),
    );
    expect(screen.getByText("Failed", { exact: true })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Tool details:/ })).toBeNull();
    for (const result of [
      undefined,
      tool('{"error":"ordinary document data"}'),
      {
        ...tool("limited results"),
        additional_kwargs: {
          deerflow_tool_meta: { status: "partial_success" },
        },
      } as Message,
    ]) {
      rerender(group(result ? [invocation, result] : [invocation], false));
      expect(screen.queryByText("Failed", { exact: true })).toBeNull();
    }
  },
);

it("does not announce scheduler success when a received object is marked as failed", () => {
  const invocation = {
    ...call,
    tool_calls: [
      { id: "call-1", name: "schedule_task", args: { action: "create" } },
    ],
  } as Message;
  render(group([invocation, tool("{}", "error")], false));
  expect(
    screen.getByText("The scheduled task change didn't go through"),
  ).toBeTruthy();
  expect(screen.queryByText("Scheduled a task")).toBeNull();
  expect(screen.queryByRole("button", { name: /^Tool details:/ })).toBeNull();
});

it.each([
  "9223372036854775807",
  '{"run_id":9223372036854775807,"ratio":0.1234567890123456789}',
  '{"run_id":1,"run_id":2}',
  '""',
])(
  "displays and copies the exact received tool result: %s",
  async (content) => {
    const writeText = rs.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    render(group([call, tool(content)]));
    expand();
    const result = screen.getByRole("region", { name: "Result" });
    expect(result.querySelector("pre")?.textContent).toBe(content);
    expect(within(result).queryByText(enUS.toolCalls.truncated)).toBeNull();
    expect(within(result).queryByText(enUS.toolCalls.emptyResult)).toBeNull();
    fireEvent.click(within(result).getByRole("button"));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(content));
  },
);

describe("tool calls restored from history", () => {
  it.each(["array", "string", "string args"])(
    "restores one tool card and its result from %s tool calls",
    (shape) => {
      const args = {
        description: "执行压缩(先备份assets...)",
        query: "example",
      };
      const calls = [
        {
          id: "call-1",
          name: "mcp_lookup",
          args: shape === "string args" ? JSON.stringify(args) : args,
        },
      ];
      // Exercise the actual REST response parser, history projection and
      // grouping used on reload, rather than calling the step converter.
      const page = parseThreadMessagesPageResponse(
        JSON.parse(
          JSON.stringify({
            data: [
              {
                run_id: "run-1",
                seq: 1,
                content: {
                  ...call,
                  content: "Preparing the archive.",
                  tool_calls:
                    shape === "string" ? JSON.stringify(calls) : calls,
                },
              },
              { run_id: "run-1", seq: 2, content: tool("archive ready") },
            ],
            has_more: false,
            next_before_seq: null,
          }),
        ),
      );
      const messages = buildVisibleHistoryMessages(
        flattenThreadHistoryPages([page]),
        new Set(),
      );
      const groups = getMessageGroups(messages);
      expect(groups).toHaveLength(1);
      expect(groups[0]?.type).toBe("assistant:processing");
      render(group(groups[0]!.messages));
      expect(screen.getByText("Preparing the archive.")).toBeTruthy();
      expect(screen.getByText(args.description)).toBeTruthy();
      expect(
        screen.getAllByRole("button", {
          name: "Tool details: mcp_lookup (call-1)",
        }),
      ).toHaveLength(1);
      expand();
      expect(
        screen.getByRole("region", { name: "Result" }).textContent,
      ).toContain("archive ready");
      expect(
        screen.getByRole("region", { name: "Input" }).textContent,
      ).toContain("example");
    },
  );
});

it.each(["array", "string", "string args"])(
  "renders a complete bash description from %s without character steps",
  (shape) => {
    const args = {
      description: "执行压缩(先备份assets...)",
      command: "echo hello",
    };
    const calls = [
      {
        id: "bash-1",
        name: "bash",
        args: shape === "string args" ? JSON.stringify(args) : args,
      },
    ];
    render(
      group([
        {
          type: "ai",
          id: "ai-bash",
          content: "",
          tool_calls: shape === "string" ? JSON.stringify(calls) : calls,
        } as unknown as Message,
      ]),
    );
    expect(screen.getByText(args.description)).toBeTruthy();
    expect(screen.getByText(args.command)).toBeTruthy();
    expect(screen.queryByText(/more steps?/)).toBeNull();
  },
);

it.each([null, {}, 42, "invalid JSON", "null", "{}", '[null,42,"x",{}]'])(
  "keeps assistant text visible with invalid tool calls %j",
  (tool_calls) => {
    render(
      group([
        {
          type: "ai",
          id: "ai-invalid",
          content: "The answer survives.",
          tool_calls,
        } as unknown as Message,
      ]),
    );
    expect(screen.getByText("The answer survives.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Tool details:/ })).toBeNull();
  },
);
