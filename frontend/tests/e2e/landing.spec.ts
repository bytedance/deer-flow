import { expect, test } from "@playwright/test";

import { DEMO_THREAD_IDS } from "@/core/threads/static-demo";

import { mockLangGraphAPI } from "./utils/mock-api";

test.describe("Landing page", () => {
  test("renders the header, hero, and interactive 3-tier architecture blueprint", async ({
    page,
  }) => {
    await page.goto("/");

    await expect(
      page.locator("header").first().getByText("DeerFlow", { exact: true }),
    ).toBeVisible();
    await expect(page.locator("h1")).toHaveCount(1);
    await expect(page.locator("h1")).toContainText("DeerFlow");

    // "Get Started" call-to-action button in hero
    await expect(
      page.locator("main").getByRole("link", { name: /get started/i }),
    ).toBeVisible();

    // Interactive 3-tier Agent Harness Blueprint renders core runtime & modules
    const diagram = page.locator("#architecture");
    await expect(diagram).toBeVisible();
    await expect(diagram.getByText("Lead Agent Loop")).toBeVisible();
    await expect(diagram.getByText("Subagent Orchestrator")).toBeVisible();
    await expect(diagram.getByText("Models")).toBeVisible();
    await expect(diagram.getByText("Sandboxes")).toBeVisible();
    await expect(diagram.getByText("Skills")).toBeVisible();
    await expect(diagram.getByText("MCP Tools")).toBeVisible();

    const trace = diagram.getByTestId("architecture-trace");
    await expect(trace).toContainText("skill:deep-research");

    // Switching workflow mode updates the live execution trace
    const sandboxTab = diagram.getByRole("tab", { name: "Code & Sandbox" });
    await sandboxTab.click();
    await expect(sandboxTab).toHaveAttribute("aria-selected", "true");
    await expect(trace).toContainText("sandbox:exec tests");
  });

  test("defaults to light theme and toggles dark mode", async ({ page }) => {
    await page.goto("/");

    const html = page.locator("html");
    await expect(html).not.toHaveClass(/\bdark\b/);

    await page.getByRole("button", { name: /switch to dark theme/i }).click();
    await expect(html).toHaveClass(/\bdark\b/);

    await page.getByRole("button", { name: /switch to light theme/i }).click();
    await expect(html).not.toHaveClass(/\bdark\b/);
  });

  test("toggles landing copy between English and Chinese", async ({ page }) => {
    await page.goto("/");

    await expect(page.locator("h1")).toContainText(
      "DeerFlow: Open-Source SuperAgent Harness.",
    );

    await page.getByRole("button", { name: /switch language/i }).click();
    await page.getByRole("menuitem", { name: /简体中文/ }).click();
    await expect(page.getByRole("menu")).toBeHidden();

    await expect(page.locator("h1")).toContainText(
      "DeerFlow：开源超级智能体引擎",
    );
    await expect(page.locator("html")).toHaveAttribute("lang", "zh-CN");

    await page.getByRole("button", { name: "切换语言" }).click();
    await page.getByRole("menuitem", { name: /English/ }).click();
    await expect(page.getByRole("menu")).toBeHidden();

    await expect(page.locator("h1")).toContainText(
      "DeerFlow: Open-Source SuperAgent Harness.",
    );
    await expect(page.locator("html")).toHaveAttribute("lang", "en-US");
  });

  test("shows announcement banner and allows dismissal", async ({ page }) => {
    await page.goto("/");

    const dismissButton = page.getByRole("button", {
      name: /dismiss announcement/i,
    });
    await expect(dismissButton).toBeVisible();
    await expect
      .poll(() =>
        page.evaluate(() =>
          getComputedStyle(document.documentElement)
            .getPropertyValue("--df-header-height")
            .trim(),
        ),
      )
      .toBe("100px");

    await dismissButton.click();
    await expect(dismissButton).toBeHidden();
    await expect
      .poll(() =>
        page.evaluate(() =>
          getComputedStyle(document.documentElement)
            .getPropertyValue("--df-header-height")
            .trim(),
        ),
      )
      .toBe("64px");
  });

  for (const width of [320, 375, 390]) {
    test(`does not overflow at ${width}px width`, async ({ page }) => {
      await page.setViewportSize({ width, height: 812 });
      await page.goto("/");

      await expect
        .poll(() => page.evaluate(() => document.documentElement.scrollWidth))
        .toBeLessThanOrEqual(width);
      await expect(page.locator("main").first()).toBeInViewport();
    });
  }

  test("Get Started link navigates to workspace", async ({
    page,
  }, testInfo) => {
    mockLangGraphAPI(page);

    await page.goto("/");

    const getStarted = page
      .locator("main")
      .getByRole("link", { name: /get started/i });
    await getStarted.click();

    if (testInfo.project.name === "static-website") {
      // In static mode `/workspace` redirects to the demo thread, not /chats/new.
      // The demo-thread page is a heavy client-side route; the navigation can
      // take well over the default 5s expect timeout on a cold static server,
      // so keep the original 30s window here.
      await expect(page).toHaveURL(
        new RegExp(`/workspace/chats/${DEMO_THREAD_IDS[0]}$`),
        { timeout: 30_000 },
      );
    } else {
      // Full deployment: `/` redirects into the app, Get Started opens a new chat.
      await page.waitForURL("**/workspace/chats/new");
      await expect(page).toHaveURL(/\/workspace\/chats\/new/);
    }
  });
});
