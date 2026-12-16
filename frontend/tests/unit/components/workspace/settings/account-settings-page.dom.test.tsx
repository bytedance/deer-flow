import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { cleanup, render, screen } from "@testing-library/react";

import { AccountSettingsPage } from "@/components/workspace/settings/account-settings-page";
import { useAuth } from "@/core/auth/AuthProvider";
import { enUS } from "@/core/i18n/locales/en-US";

rs.mock("@/core/auth/AuthProvider", () => ({ useAuth: rs.fn() }));
rs.mock("@/core/i18n/hooks", () => ({ useI18n: () => ({ t: enUS }) }));

afterEach(() => {
  cleanup();
  rs.clearAllMocks();
});

function renderWithUser(user: {
  email: string;
  oauth_provider: string | null;
}) {
  rs.mocked(useAuth).mockReturnValue({
    user: {
      id: "u-1",
      system_role: "user",
      needs_setup: false,
      ...user,
    },
    isAuthenticated: true,
    isLoading: false,
    refreshUser: rs.fn(),
    applyUser: rs.fn(),
    logout: rs.fn(),
  } as ReturnType<typeof useAuth>);
  render(<AccountSettingsPage />);
  const emailValue = screen.getByText(
    enUS.settings.account.email,
  ).nextElementSibling;
  return emailValue?.textContent ?? null;
}

describe("AccountSettingsPage email display", () => {
  it("shows a dash for OAuth placeholder emails ending in @sso.example", () => {
    expect(
      renderWithUser({
        email: "oauth-user@sso.example",
        oauth_provider: "keycloak",
      }),
    ).toBe("—");
    expect(screen.queryByText("oauth-user@sso.example")).toBeNull();
  });

  it("shows a real OAuth email", () => {
    expect(
      renderWithUser({
        email: "real@example.com",
        oauth_provider: "keycloak",
      }),
    ).toBe("real@example.com");
  });

  it("keeps a non-OAuth email even if it ends in @sso.example", () => {
    expect(
      renderWithUser({
        email: "local@sso.example",
        oauth_provider: null,
      }),
    ).toBe("local@sso.example");
  });
});
