import type { Message } from "@langchain/langgraph-sdk";
import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { cleanup, render, screen, within } from "@testing-library/react";
import { createElement } from "react";

import { MessageGroup } from "@/components/workspace/messages/message-group";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";

rs.mock("@/components/workspace/artifacts", () => ({
  useArtifacts: () => ({
    artifacts: [],
    setArtifacts: () => undefined,
    selectedArtifact: null,
    autoSelect: false,
    select: () => undefined,
    deselect: () => undefined,
    open: false,
    autoOpen: false,
    setOpen: () => undefined,
  }),
}));

afterEach(() => {
  cleanup();
  rs.restoreAllMocks();
});

describe("MessageGroup web search reconciliation", () => {
  it("keeps duplicate URL summaries attached to their own rows after rerender", () => {
    const consoleError = rs
      .spyOn(console, "error")
      .mockImplementation(() => undefined);
    const initialResults = [
      {
        title: "First source",
        url: "https://example.com/shared",
        snippet: "FIRST_BEFORE",
      },
      {
        title: "Second source",
        url: "https://example.com/shared",
        snippet: "SECOND_BEFORE",
      },
    ];
    const view = render(searchGroup(initialResults));

    expect(
      within(screen.getByRole("list")).getAllByRole("listitem"),
    ).toHaveLength(2);
    view.rerender(
      searchGroup([
        { ...initialResults[0], snippet: "FIRST_AFTER" },
        { ...initialResults[1], snippet: "SECOND_AFTER" },
      ]),
    );

    const rows = within(screen.getByRole("list")).getAllByRole("listitem");
    expect(within(rows[0]!).getByText("First source")).toBeTruthy();
    expect(within(rows[0]!).getByText("FIRST_AFTER")).toBeTruthy();
    expect(within(rows[0]!).queryByText("SECOND_AFTER")).toBeNull();
    expect(within(rows[1]!).getByText("Second source")).toBeTruthy();
    expect(within(rows[1]!).getByText("SECOND_AFTER")).toBeTruthy();
    expect(within(rows[1]!).queryByText("FIRST_AFTER")).toBeNull();
    expect(screen.queryByText("FIRST_BEFORE")).toBeNull();
    expect(screen.queryByText("SECOND_BEFORE")).toBeNull();
    expect(
      consoleError.mock.calls.filter(
        ([message]) =>
          typeof message === "string" &&
          (message.includes("unique") || message.includes("same key")) &&
          message.includes("key"),
      ),
    ).toEqual([]);
  });

  it("uses the source URL as the link label for a blank title", () => {
    const url = "https://example.com/titleless";
    render(searchGroup([{ title: " \n ", url }]));

    const link = screen.getByRole("link", { name: url });
    expect(link.textContent).toBe(url);
    expect(link.getAttribute("href")).toBe(url);
  });
});

describe("MessageGroup computer steps", () => {
  function computerGroup(name: string, args: Record<string, unknown>) {
    const messages: Message[] = [
      {
        id: `ai-${name}`,
        type: "ai",
        content: "",
        tool_calls: [{ id: `${name}-call`, name, args }],
      } as Message,
      {
        id: `${name}-result`,
        type: "tool",
        name,
        tool_call_id: `${name}-call`,
        content: JSON.stringify({ ok: true }),
      } as Message,
    ];
    return createElement(
      I18nContext.Provider,
      { value: { locale: "en-US", setLocale: () => undefined, t: enUS } },
      createElement(MessageGroup, { messages }),
    );
  }

  it("labels a typing step without putting the typed text in the label", () => {
    render(
      computerGroup("computer_type", {
        snapshot_id: "snap-1",
        text: "TYPED_TEXT_SENTINEL",
      }),
    );
    expect(screen.getByText(enUS.computerUse.tools.type)).toBeTruthy();
    expect(screen.queryByText(/TYPED_TEXT_SENTINEL/)).toBeNull();
    // Without a live session there is nothing to reveal.
    expect(
      screen.queryByRole("button", {
        name: enUS.computerUse.tools.showLiveDesktop,
      }),
    ).toBeNull();
  });

  it("labels a stored-secret typing step on its own", () => {
    render(
      computerGroup("computer_type_secret", {
        snapshot_id: "snap-1",
        secret_ref: "SECRET_REF_SENTINEL",
      }),
    );
    expect(screen.getByText(enUS.computerUse.tools.typeSecret)).toBeTruthy();
    expect(screen.queryByText(enUS.computerUse.tools.generic)).toBeNull();
    expect(screen.queryByText(/SECRET_REF_SENTINEL/)).toBeNull();
  });

  it("names the pressed key and labels unknown desktop tools generically", () => {
    render(computerGroup("computer_key", { snapshot_id: "s", key: "return" }));
    expect(screen.getByText(enUS.computerUse.tools.key("return"))).toBeTruthy();
    cleanup();
    render(computerGroup("computer_future_tool", {}));
    expect(screen.getByText(enUS.computerUse.tools.generic)).toBeTruthy();
  });
});

function searchGroup(results: unknown[]) {
  const messages: Message[] = [
    {
      id: "ai-search",
      type: "ai",
      content: "",
      tool_calls: [
        {
          id: "search-call",
          name: "web_search",
          args: { query: "renewable energy" },
        },
      ],
    } as Message,
    {
      id: "search-result",
      type: "tool",
      name: "web_search",
      tool_call_id: "search-call",
      content: JSON.stringify(results),
    } as Message,
  ];
  return createElement(
    I18nContext.Provider,
    {
      value: {
        locale: "en-US",
        setLocale: () => undefined,
        t: enUS,
      },
    },
    createElement(MessageGroup, { messages }),
  );
}
