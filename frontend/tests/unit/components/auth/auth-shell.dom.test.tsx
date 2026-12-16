import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { AuthErrorAlert, AuthShell } from "@/components/auth/auth-shell";
import { PasswordInput } from "@/components/auth/password-input";
import { enUS } from "@/core/i18n/locales/en-US";
import { zhCN } from "@/core/i18n/locales/zh-CN";

let locale: "en-US" | "zh-CN" | undefined = "en-US";

rs.mock("@/core/i18n/hooks", () => ({
  useI18n: () => ({
    ...(locale ? { locale } : {}),
    t: locale === "zh-CN" ? zhCN : enUS,
  }),
}));

afterEach(() => {
  cleanup();
  locale = "en-US";
});

describe("AuthShell", () => {
  it("renders the brand header, subtitle, and children for English", () => {
    render(
      <AuthShell>
        <p>Auth content</p>
      </AuthShell>,
    );

    expect(screen.getByTestId("auth-shell")).toBeTruthy();
    expect(screen.getByText("XIAOE")).toBeTruthy();
    expect(screen.getByText(enUS.login.brandSubtitle)).toBeTruthy();
    expect(screen.getByText("Auth content")).toBeTruthy();
  });

  it("uses the Chinese brand name", () => {
    locale = "zh-CN";
    render(
      <AuthShell>
        <p>内容</p>
      </AuthShell>,
    );

    expect(screen.getByText("小易")).toBeTruthy();
    expect(screen.getByText(zhCN.login.brandSubtitle)).toBeTruthy();
  });

  it("falls back to the English brand when locale is unavailable", () => {
    locale = undefined;
    render(
      <AuthShell>
        <p>内容</p>
      </AuthShell>,
    );

    expect(screen.getByText("XIAOE")).toBeTruthy();
  });

  it("renders errors in an alert card", () => {
    render(<AuthErrorAlert>Something went wrong</AuthErrorAlert>);
    expect(screen.getByRole("alert").textContent).toContain(
      "Something went wrong",
    );
  });
});

describe("PasswordInput", () => {
  it("toggles password visibility", () => {
    render(<PasswordInput aria-label="Password" autoComplete="new-password" />);
    const input = screen.getByLabelText<HTMLInputElement>("Password");
    expect(input.type).toBe("password");
    expect(input.getAttribute("autocomplete")).toBe("new-password");

    fireEvent.click(
      screen.getByRole("button", { name: enUS.login.showPassword }),
    );
    expect(input.type).toBe("text");
    expect(
      screen.getByRole("button", { name: enUS.login.hidePassword }),
    ).toBeTruthy();

    fireEvent.click(
      screen.getByRole("button", { name: enUS.login.hidePassword }),
    );
    expect(input.type).toBe("password");
  });
});
