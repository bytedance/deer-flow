import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { createElement } from "react";
import { toast } from "sonner";

import { TooltipProvider } from "@/components/ui/tooltip";
import { AgentCard } from "@/components/workspace/agents/agent-card";
import { deleteAgent } from "@/core/agents/api";
import { GatewayApiError } from "@/core/api/errors";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";

rs.mock("next/navigation", () => ({
  useRouter: () => ({ push: rs.fn() }),
}));

afterEach(() => {
  cleanup();
  rs.restoreAllMocks();
});

function renderAgentCard() {
  const queryClient = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  return render(
    createElement(
      QueryClientProvider,
      { client: queryClient },
      createElement(
        I18nContext.Provider,
        {
          value: {
            locale: "en-US",
            setLocale: rs.fn(),
            t: enUS,
          },
        },
        createElement(
          TooltipProvider,
          null,
          createElement(AgentCard, {
            agent: {
              name: "busy-agent",
              description: "Active agent",
              model: null,
              tool_groups: null,
              skills: null,
              soul: "",
            },
          }),
        ),
      ),
    ),
  );
}

describe("agent deletion 409 conflict handling", () => {
  it("deleteAgent parses coded 409 responses into GatewayApiError", async () => {
    rs.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          detail: {
            code: "agent_has_active_runs",
            message: "Agent 'busy-agent' is currently running.",
          },
        }),
        { status: 409, headers: { "Content-Type": "application/json" } },
      ),
    );

    let caught: unknown;
    try {
      await deleteAgent("busy-agent");
    } catch (err) {
      caught = err;
    }

    expect(caught).toBeInstanceOf(GatewayApiError);
    expect(caught).toMatchObject({
      status: 409,
      code: "agent_has_active_runs",
    });
  });

  it.each([
    ["agent_has_active_runs", enUS.agents.deleteActiveRunsError],
    ["agent_deletion_in_progress", enUS.agents.deleteInProgressError],
    ["agent_delete_conflict", enUS.agents.deleteConflictError],
  ])(
    "AgentCard surfaces localized toast for 409 %s without closing the dialog",
    async (code, expectedMessage) => {
      const toastError = rs.spyOn(toast, "error").mockImplementation(() => "");
      rs.spyOn(globalThis, "fetch").mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            detail: { code, message: "raw backend message" },
          }),
          { status: 409, headers: { "Content-Type": "application/json" } },
        ),
      );

      renderAgentCard();
      fireEvent.click(screen.getByTitle(enUS.agents.delete));
      fireEvent.click(screen.getByRole("button", { name: enUS.common.delete }));

      await waitFor(() => {
        expect(toastError).toHaveBeenCalledWith(expectedMessage);
      });
      expect(screen.getByText(enUS.agents.deleteConfirm)).toBeTruthy();
    },
  );
});
