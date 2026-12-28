import { describe, expect, it } from "@rstest/core";

import {
  classifyInstallFailure,
  computerUseState,
  findComputerUseInstallation,
  permissionState,
} from "@/core/capabilities/computer-use";
import { CapabilityRequestError } from "@/core/capabilities/errors";
import type { CapabilityInstallation } from "@/core/capabilities/types";

function item(
  overrides: Partial<CapabilityInstallation> = {},
): CapabilityInstallation {
  return {
    id: "computer-use",
    plugin_id: "computer-use",
    adapter: "computer_use",
    name: "Computer use",
    description: "",
    reference: "computer-use",
    installed: false,
    enabled: true,
    version: null,
    scope: "user",
    auth_status: "required",
    health: "unknown",
    category: null,
    icon: null,
    ...overrides,
  };
}

describe("computer use status", () => {
  it("keeps enabled, installed and ready apart", () => {
    expect(computerUseState(undefined)).toBe("unknown");
    expect(computerUseState(item(), true)).toBe("unavailable");
    expect(computerUseState(item({ enabled: false, installed: true }))).toBe(
      "off",
    );
    // An installed driver without an app allowlist is not ready.
    expect(computerUseState(item({ installed: true }))).toBe("needsSetup");
    expect(computerUseState(item({ auth_status: "configured" }))).toBe("ready");
  });

  it("finds only the computer_use adapter's item", () => {
    const foreign = item({ adapter: "mcp" });
    const own = item();
    expect(findComputerUseInstallation([foreign, own], "computer-use")).toBe(
      own,
    );
    expect(findComputerUseInstallation([foreign], "computer-use")).toBe(
      undefined,
    );
  });

  it("treats an unprobed permission as not checked, never as granted", () => {
    expect(permissionState(null)).toBe("notChecked");
    expect(permissionState(undefined)).toBe("notChecked");
    expect(permissionState(true)).toBe("granted");
    expect(permissionState(false)).toBe("missing");
  });

  it("classifies install failures by HTTP status", () => {
    expect(classifyInstallFailure(new CapabilityRequestError(409, "x"))).toBe(
      "refused",
    );
    expect(classifyInstallFailure(new CapabilityRequestError(422, null))).toBe(
      "unsupportedPlatform",
    );
    expect(classifyInstallFailure(new CapabilityRequestError(403, null))).toBe(
      "forbidden",
    );
    expect(classifyInstallFailure(new CapabilityRequestError(502, null))).toBe(
      "failed",
    );
    expect(classifyInstallFailure(new TypeError("Failed to fetch"))).toBe(
      "network",
    );
  });
});
