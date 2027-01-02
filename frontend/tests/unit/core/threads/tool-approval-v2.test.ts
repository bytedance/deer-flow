import { describe, expect, it } from "@rstest/core";

import {
  createHitlApprovalResponses,
  parseHitlApprovalRequest,
} from "@/core/messages/human-input";
import {
  effectiveApprovalMode,
  withEffectiveApprovalMode,
  type ApprovalMode,
} from "@/core/threads/tool-approvals";

describe("tool approval v2", () => {
  it("preserves the exact editable operation and live child routing", () => {
    const request = parseHitlApprovalRequest({
      kind: "hitl_approval",
      version: 2,
      request_id: "review",
      transport: "live",
      run_id: "run",
      actions: [
        {
          request_id: "review",
          tool_call_id: "call",
          tool_name: "send_email",
          args_summary: { recipient: "a@example.test" },
          args: { recipient: "a@example.test" },
          args_schema: { type: "object" },
          fingerprint: "fingerprint",
          grant_allowed: true,
        },
      ],
      allowed_decisions: ["approve", "approve_thread", "reject", "edit"],
      pending_tool_call_ids: ["call"],
    });
    expect(request?.transport).toBe("live");
    expect(request?.actions[0]?.args).toEqual({ recipient: "a@example.test" });
    expect(
      createHitlApprovalResponses(request!, { call: "edit" }, "", {
        call: { recipient: "b@example.test" },
      })?.[0]?.args,
    ).toEqual({ recipient: "b@example.test" });
  });

  it("does not accept malformed live routing", () => {
    expect(
      parseHitlApprovalRequest({
        kind: "hitl_approval",
        version: 2,
        transport: "live",
      }),
    ).toBeNull();
  });
});

describe("stored approval mode under the current policy", () => {
  it.each<
    [ApprovalMode | undefined, ApprovalMode, ApprovalMode[], ApprovalMode]
  >([
    [undefined, "auto", ["ask", "auto"], "auto"],
    ["full", "ask", ["ask", "auto", "full"], "full"],
    ["full", "ask", ["ask", "auto"], "ask"],
    ["full", "auto", ["ask", "auto"], "auto"],
    ["auto", "ask", ["ask"], "ask"],
    // The default is more permissive than the selection.
    ["auto", "full", ["full", "ask"], "ask"],
    ["ask", "full", ["full", "auto"], "auto"],
    ["ask", "full", ["full"], "full"],
  ])(
    "selected %s with default %s in %j runs as %s",
    (selected, default_mode, allowed_modes, expected) => {
      // The gate being off never loosens the mode that is sent.
      for (const enabled of [true, false]) {
        const feature = { enabled, default_mode, allowed_modes };
        expect(effectiveApprovalMode(selected, feature)).toBe(expected);
        expect(
          withEffectiveApprovalMode({ tool_approval_mode: selected }, feature)
            .tool_approval_mode,
        ).toBe(selected && expected);
      }
    },
  );

  it("keeps other settings, and the stored mode until the policy loads", () => {
    const settings = { tool_approval_mode: "full" as const, other: 1 };
    expect(
      withEffectiveApprovalMode(settings, {
        enabled: false,
        default_mode: "ask",
        allowed_modes: ["ask", "auto"],
      }),
    ).toEqual({ tool_approval_mode: "ask", other: 1 });
    expect(withEffectiveApprovalMode(settings, undefined)).toBe(settings);
  });
});
