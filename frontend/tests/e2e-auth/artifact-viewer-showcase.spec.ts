import { expect, test } from "@playwright/test";

/**
 * The default E2E config runs with auth disabled, so it cannot see this: the
 * standalone artifact window must stay reachable for a logged-out visitor when
 * the target is a public showcase artifact, and must not for anything else.
 */

// An allowlisted showcase artifact — see STATIC_DEMO_ARTIFACTS.
const DEMO_THREAD_ID = "3823e443-4e2b-4679-b496-a9506eae462b";
const DEMO_ARTIFACT = "/mnt/user-data/outputs/fei-fei-li-podcast-timeline.md";

function viewerUrl(params: Record<string, string>) {
  return `/artifacts/view?${new URLSearchParams(params).toString()}`;
}

test.describe("standalone artifact viewer access", () => {
  test("renders a public showcase artifact without a session", async ({
    page,
  }) => {
    const errors: string[] = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto(
      viewerUrl({
        path: DEMO_ARTIFACT,
        thread_id: DEMO_THREAD_ID,
        mock: "true",
      }),
    );

    await expect(page).toHaveURL(/\/artifacts\/view/);
    await expect(
      page.getByText("fei-fei-li-podcast-timeline.md").first(),
    ).toBeVisible({ timeout: 15_000 });
    await expect(page.locator("h1").first()).toBeVisible({ timeout: 15_000 });
    await expect(
      page.getByRole("button", {
        name: "Download fei-fei-li-podcast-timeline.md",
        exact: true,
      }),
    ).toBeVisible();
    expect(errors).toEqual([]);
  });

  test("keeps the 2026 Horizons theme and section navigation working in the sandbox", async ({
    page,
  }) => {
    await page.emulateMedia({ colorScheme: "light" });
    // The artwork and its script are bundled. External font styles are optional.
    await page.route(
      /^https:\/\/(?:fonts\.googleapis\.com|fonts\.gstatic\.com|cdnjs\.cloudflare\.com)\//,
      (route) => route.abort(),
    );
    const errors: string[] = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto(
      viewerUrl({
        path: "/mnt/user-data/outputs/index.html",
        thread_id: "7cfa5f8f-a2f8-47ad-acbd-da7137baf990",
        mock: "true",
      }),
    );

    const frame = page.locator('iframe[title="Artifact preview"]');
    await expect(frame).toHaveAttribute("sandbox", "allow-scripts allow-forms");
    const report = frame.contentFrame();
    const overview = report.getByRole("link", {
      name: "Overview",
      exact: true,
    });
    await expect(overview).toBeVisible();
    await expect
      .poll(() => overview.evaluate((link) => link.ownerDocument.readyState))
      .toBe("complete");
    await report.locator("#themeToggle").click();
    await expect(report.locator("html")).toHaveAttribute("data-theme", "dark");
    await overview.click();
    await expect(
      report.getByRole("heading", { name: "The 2026 Landscape" }),
    ).toBeInViewport();
    await expect
      .poll(() => overview.evaluate(() => window.scrollY))
      .toBeGreaterThan(0);
    expect(errors).toEqual([]);
  });

  test("sends a logged-out visitor to login for a non-public artifact", async ({
    page,
  }) => {
    await page.goto(
      viewerUrl({
        path: "/mnt/user-data/outputs/private-notes.md",
        thread_id: DEMO_THREAD_ID,
        mock: "true",
      }),
    );

    await expect(page).toHaveURL(/\/login\?next=/, { timeout: 15_000 });
  });

  test("sends a logged-out visitor to login when the mock flag is absent", async ({
    page,
  }) => {
    await page.goto(
      viewerUrl({ path: DEMO_ARTIFACT, thread_id: DEMO_THREAD_ID }),
    );

    await expect(page).toHaveURL(/\/login\?next=/, { timeout: 15_000 });
  });
});
