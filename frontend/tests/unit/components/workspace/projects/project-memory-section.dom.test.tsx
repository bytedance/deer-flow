import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";

import { ProjectMemorySection } from "@/components/workspace/projects/project-memory-section";
import { I18nProvider } from "@/core/i18n/context";

const mocks = rs.hoisted(() => ({
  mutate: rs.fn(),
  pending: false,
  error: false,
  canManageRules: false,
  rulesOnly: false,
  hasNextPage: false,
  sourceUnavailable: false,
  fetchNextPage: rs.fn(),
}));
const pendingRule = {
  id: "change-1",
  fact_id: "rule-1",
  old_content: "Use API v1",
  source_quote: "From November, use API v2 instead.",
  source_thread_id: "t1",
  source_message_seq: 7,
  suggested_text: null,
  effective_on: null,
};
rs.mock("@/core/projects/memory", () => ({
  useProjectMemory: () => ({
    data: {
      enabled: true,
      max_facts: 30,
      facts: mocks.rulesOnly
        ? []
        : [
            {
              id: "f1",
              content: "Use API v2",
              source_thread_id: "t1",
              created_at: "2026-11-10",
            },
          ],
      can_manage_rules: mocks.canManageRules,
      pending_rule_changes: mocks.rulesOnly ? [pendingRule] : [],
      retained_rules: mocks.rulesOnly
        ? [
            {
              id: "rule-1",
              state: "active",
              content: mocks.sourceUnavailable ? null : "Use API v1",
              effective_on: "2026-10-01",
              retired_on: null,
            },
          ]
        : [],
    },
    isError: mocks.error,
    refetch: rs.fn(),
    hasNextPage: mocks.rulesOnly || mocks.hasNextPage,
    fetchNextPage: mocks.fetchNextPage,
  }),
  useProjectMemoryAction: () => ({
    mutate: mocks.mutate,
    isPending: mocks.pending,
  }),
}));

const project = {
  id: "p1",
  name: "Finance",
  instructions: "Use Chinese",
  status: "active" as const,
  presentation: {},
  created_at: "",
  updated_at: "",
};
function show(
  dirty = false,
  maxBytes = 8192,
  status: "active" | "archived" = "active",
) {
  return render(
    <I18nProvider initialLocale="en-US">
      <ProjectMemorySection
        project={{ ...project, status }}
        hasUnsavedInstructions={dirty}
        maxBytes={maxBytes}
      />
    </I18nProvider>,
  );
}
beforeEach(() => {
  mocks.mutate.mockClear();
  mocks.pending = false;
  mocks.error = false;
  mocks.canManageRules = false;
  mocks.rulesOnly = false;
  mocks.hasNextPage = false;
  mocks.sourceUnavailable = false;
  mocks.fetchNextPage.mockClear();
});
afterEach(cleanup);

describe("Project memory controls", () => {
  it("sends the saved instruction value when promoting and exposes deletion", () => {
    show();
    fireEvent.click(
      screen.getByRole("button", { name: "Move to instructions" }),
    );
    expect(mocks.mutate).toHaveBeenCalledWith(
      { kind: "promote", factId: "f1", instructions: "Use Chinese" },
      expect.any(Object),
    );
    fireEvent.click(screen.getByRole("button", { name: "Delete: Use API v2" }));
    expect(mocks.mutate).toHaveBeenCalledWith(
      { kind: "delete", factId: "f1" },
      expect.any(Object),
    );
  });
  it("blocks promotion while instructions are dirty or would exceed the cap", () => {
    const view = show(true);
    expect(
      screen
        .getByRole("button", {
          name: "Move to instructions",
        })
        .hasAttribute("disabled"),
    ).toBe(true);
    view.unmount();
    show(false, 12);
    expect(
      screen
        .getByRole("button", {
          name: "Move to instructions",
        })
        .hasAttribute("disabled"),
    ).toBe(true);
  });
  it("keeps facts visible while turning automatic extraction off", () => {
    show();
    fireEvent.click(
      screen.getByRole("switch", { name: "Automatic extraction" }),
    );
    expect(mocks.mutate).toHaveBeenCalledWith(
      { kind: "toggle", enabled: false },
      expect.any(Object),
    );
    expect(screen.getByText("Use API v2")).toBeTruthy();
  });
  it("renders an error instead of an empty memory state", () => {
    mocks.error = true;
    show();
    expect(screen.getByRole("alert").textContent).toContain(
      "Couldn’t load project memory",
    );
    expect(screen.queryByText("Use API v2")).toBeNull();
  });
  it("lets an owner track an ordinary fact as a rule", () => {
    mocks.canManageRules = true;
    show();
    fireEvent.click(screen.getByRole("button", { name: "Track as rule" }));
    expect(mocks.mutate).toHaveBeenCalledWith(
      { kind: "track", factId: "f1" },
      expect.any(Object),
    );
  });

  it("shows tracked rules independently of ordinary facts and loads older versions", () => {
    mocks.rulesOnly = true;
    show();
    const retained = screen.getByRole("region", { name: "Tracked rules" });
    expect(retained.textContent).toContain("Use API v1");
    expect(retained.textContent).toContain("2026-10-01");
    fireEvent.click(
      screen.getByRole("button", { name: "Load more rules and changes" }),
    );
    expect(mocks.fetchNextPage).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: "Withdraw only" })).toBeNull();
    expect(
      screen.queryByRole("button", { name: /Delete tracked rule/ }),
    ).toBeNull();
  });

  it("exposes pagination when all current cards are unavailable", () => {
    mocks.hasNextPage = true;
    show();
    fireEvent.click(
      screen.getByRole("button", { name: "Load more rules and changes" }),
    );
    expect(mocks.fetchNextPage).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("region", { name: "Tracked rules" })).toBeNull();
    expect(
      screen.queryByRole("region", { name: "Changes to review" }),
    ).toBeNull();
  });

  it("requires confirmation before deleting a tracked rule whose source is unavailable", () => {
    mocks.canManageRules = true;
    mocks.rulesOnly = true;
    mocks.sourceUnavailable = true;
    show();
    const remove = screen.getByRole("button", {
      name: "Delete tracked rule with unavailable source",
    });
    fireEvent.click(remove);
    const dialog = screen.getByRole("dialog", {
      name: "Delete this tracked rule?",
    });
    expect(mocks.mutate).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(mocks.mutate).not.toHaveBeenCalled();
    fireEvent.click(remove);
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Delete tracked rule",
      }),
    );
    expect(mocks.mutate).toHaveBeenCalledWith(
      { kind: "delete", factId: "rule-1" },
      expect.any(Object),
    );
  });

  it("keeps a tracked rule visible and omits its delete control in an archived project", () => {
    mocks.canManageRules = true;
    mocks.rulesOnly = true;
    show(false, 8192, "archived");
    const retained = screen.getByRole("region", { name: "Tracked rules" });
    expect(within(retained).getByText("Use API v1")).toBeTruthy();
    expect(
      within(retained).queryByRole("button", { name: /Delete tracked rule/ }),
    ).toBeNull();
  });

  it("requires a date and a verbatim excerpt to replace, while allowing withdrawal alone", () => {
    mocks.canManageRules = true;
    mocks.rulesOnly = true;
    show();
    const pending = screen.getByRole("region", { name: "Changes to review" });
    expect(
      within(pending).getByRole("heading", { name: "Current rule" }),
    ).toBeTruthy();
    expect(
      within(pending).getByRole("heading", { name: "Conversation excerpt" }),
    ).toBeTruthy();
    expect(pending.textContent).toContain(pendingRule.old_content);
    expect(pending.textContent).toContain(pendingRule.source_quote);
    const replace = screen.getByRole("button", { name: "Replace rule" });
    const withdraw = screen.getByRole("button", { name: "Withdraw only" });
    expect(replace.hasAttribute("disabled")).toBe(true);
    expect(withdraw.hasAttribute("disabled")).toBe(true);
    fireEvent.change(screen.getByLabelText("Effective date"), {
      target: { value: "2026-11-01" },
    });
    fireEvent.change(screen.getByLabelText("Replacement text"), {
      target: { value: "A paraphrase of the quote" },
    });
    expect(replace.hasAttribute("disabled")).toBe(true);
    fireEvent.click(withdraw);
    expect(mocks.mutate).toHaveBeenLastCalledWith(
      { kind: "confirm", proposal: pendingRule, effectiveOn: "2026-11-01" },
      expect.any(Object),
    );
    fireEvent.change(screen.getByLabelText("Replacement text"), {
      target: { value: "use API v2" },
    });
    fireEvent.click(replace);
    expect(mocks.mutate).toHaveBeenLastCalledWith(
      {
        kind: "confirm",
        proposal: pendingRule,
        effectiveOn: "2026-11-01",
        successorText: "use API v2",
      },
      expect.any(Object),
    );
    fireEvent.click(screen.getByRole("button", { name: "Ignore suggestion" }));
    expect(mocks.mutate).toHaveBeenLastCalledWith(
      { kind: "ignore", proposalId: "change-1" },
      expect.any(Object),
    );
  });
});
