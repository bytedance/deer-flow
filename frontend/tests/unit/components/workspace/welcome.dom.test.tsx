import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { cleanup, render, screen } from "@testing-library/react";

import { Welcome } from "@/components/workspace/welcome";
import { formatWelcomeDate } from "@/components/workspace/welcome-date";
import { enUS } from "@/core/i18n/locales/en-US";
import { zhCN } from "@/core/i18n/locales/zh-CN";

let locale: "en-US" | "zh-CN" = "en-US";
let modeParam: string | null = null;

rs.mock("next/navigation", () => ({
  useSearchParams: () =>
    new URLSearchParams(modeParam ? { mode: modeParam } : {}),
}));
rs.mock("@/core/i18n/hooks", () => ({
  useI18n: () => ({ locale, t: locale === "zh-CN" ? zhCN : enUS }),
}));

afterEach(() => {
  cleanup();
  locale = "en-US";
  modeParam = null;
  rs.useRealTimers();
});

describe("formatWelcomeDate", () => {
  it("formats Chinese dates as YYYY年M月D日 星期X", () => {
    const date = new Date(2026, 11, 15, 9, 0);
    expect(formatWelcomeDate(date, "zh-CN")).toBe("2026年12月15日 星期二");
    expect(formatWelcomeDate(new Date(2026, 0, 4), "zh-CN")).toBe(
      "2026年1月4日 星期日",
    );
  });

  it("uses a localized long date for other locales", () => {
    const date = new Date(2026, 11, 15, 9, 0);
    expect(formatWelcomeDate(date, "en-US")).toBe("Tuesday, December 15, 2026");
  });
});

describe("Welcome", () => {
  it("shows the localized current date and calendar icon instead of a greeting", () => {
    rs.useFakeTimers({ toFake: ["Date"] });
    rs.setSystemTime(new Date(2026, 11, 15, 9, 0));
    locale = "zh-CN";
    render(<Welcome />);

    expect(screen.getAllByText("2026年12月15日 星期二").length).toBeGreaterThan(
      0,
    );
    expect(screen.queryByText(zhCN.welcome.greeting)).toBeNull();
    expect(document.body.textContent).not.toContain("👋");
    expect(document.body.textContent).not.toContain("🚀");
    const icon = screen.getByTestId("welcome-date-icon");
    expect(icon.querySelector("svg")?.getAttribute("class")).toContain(
      "calendar",
    );
    expect(screen.getByText(zhCN.welcome.description)).toBeTruthy();
  });

  it("uses the rocket icon in ultra mode and keeps the date label", () => {
    rs.useFakeTimers({ toFake: ["Date"] });
    rs.setSystemTime(new Date(2026, 11, 15, 9, 0));
    render(<Welcome mode="ultra" />);

    expect(
      screen.getAllByText("Tuesday, December 15, 2026").length,
    ).toBeGreaterThan(0);
    const icon = screen.getByTestId("welcome-date-icon");
    expect(icon.querySelector("svg")?.getAttribute("class")).toContain(
      "rocket",
    );
  });

  it("keeps the skill mode heading and description", () => {
    modeParam = "skill";
    render(<Welcome />);

    expect(
      screen.getByText(`✨ ${enUS.welcome.createYourOwnSkill} ✨`),
    ).toBeTruthy();
    expect(
      screen.getByText(
        (_content, element) =>
          element?.tagName === "P" &&
          element.textContent === enUS.welcome.createYourOwnSkillDescription,
      ),
    ).toBeTruthy();
  });
});
