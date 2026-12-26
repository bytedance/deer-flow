import { expect, test, type Page } from "@playwright/test";

import { mockLangGraphAPI } from "./utils/mock-api";

test("account notification setting survives clearing browser storage", async ({
  page,
}) => {
  mockLangGraphAPI(page);
  const owner = "00000000-0000-0000-0000-000000000025";
  let enabled: boolean | null = null;
  const patches: unknown[] = [];
  await page.route("**/api/v1/auth/me", (route) =>
    route.fulfill({
      json: {
        id: owner,
        email: "preferences@example.com",
        system_role: "admin",
        needs_setup: false,
      },
    }),
  );
  await page.route("**/api/v1/auth/preferences", async (route) => {
    expect(route.request().headers()["x-expected-user-id"]).toBe(owner);
    if (route.request().method() === "PATCH") {
      const patch = route.request().postDataJSON() as {
        notification_enabled: boolean;
      };
      patches.push(patch);
      enabled = patch.notification_enabled;
      await route.fulfill({ status: 204 });
    } else {
      await route.fulfill({
        json: {
          notification_enabled: enabled,
          model_name: null,
          mode: null,
          reasoning_effort: null,
          // The UI language is already saved, so only the toggle is sent.
          locale: "en-US",
        },
      });
    }
  });
  await page.addInitScript(() => {
    Object.defineProperty(Notification, "permission", {
      configurable: true,
      get: () => "granted",
    });
  });

  async function openSettings(page: Page) {
    await page.goto("/workspace/chats/new");
    await page
      .locator("[data-sidebar='sidebar']")
      .getByRole("button", { name: /Settings and more/ })
      .click();
    await page.getByRole("menuitem", { name: "Settings", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Settings", exact: true });
    await dialog
      .getByRole("button", { name: "Notification", exact: true })
      .click();
    // Opening the dialog also waits for hydration. The mock web server starts
    // auth-disabled; refresh the real AuthProvider to this session fixture.
    const hydrated = page.waitForResponse((response) =>
      response.url().endsWith("/api/v1/auth/preferences"),
    );
    await page.evaluate(() =>
      document.dispatchEvent(new Event("visibilitychange")),
    );
    await hydrated;
    // Account resolution remounts the dialog at its default section.
    await dialog
      .getByRole("button", { name: "Notification", exact: true })
      .click();
    return dialog.getByRole("switch", { name: "Notification", exact: true });
  }

  const toggle = await openSettings(page);
  await expect(toggle).toBeChecked();
  await toggle.click();
  await expect.poll(() => enabled).toBe(false);
  await page.evaluate(() => {
    localStorage.clear();
    sessionStorage.clear();
  });
  await expect(await openSettings(page)).not.toBeChecked();
  expect(patches).toEqual([{ notification_enabled: false }]);
});

test("account sidebar layout survives clearing browser storage and cookies", async ({
  page,
}) => {
  mockLangGraphAPI(page);
  const owner = "00000000-0000-0000-0000-000000000026";
  type Layout = { version: number; primary: string[]; more: string[] };
  let layout: Layout | null = null;
  const patches: { nav_layout?: Layout }[] = [];
  await page.route("**/api/v1/auth/me", (route) =>
    route.fulfill({
      json: {
        id: owner,
        email: "layout@example.com",
        system_role: "admin",
        needs_setup: false,
      },
    }),
  );
  await page.route("**/api/v1/auth/preferences", async (route) => {
    expect(route.request().headers()["x-expected-user-id"]).toBe(owner);
    if (route.request().method() === "PATCH") {
      const patch = route.request().postDataJSON() as { nav_layout?: Layout };
      patches.push(patch);
      if ("nav_layout" in patch) layout = patch.nav_layout ?? null;
      await route.fulfill({ status: 204 });
    } else {
      await route.fulfill({
        json: {
          notification_enabled: null,
          model_name: null,
          mode: null,
          reasoning_effort: null,
          locale: "en-US",
          nav_layout: layout,
        },
      });
    }
  });

  const sidebar = page.locator("[data-sidebar='sidebar']");
  const navButtons = sidebar
    .locator('[data-workspace-nav="true"]')
    .locator("[data-sidebar='menu-button']");
  const navLabels = () =>
    navButtons.evaluateAll((buttons) =>
      buttons.map((button) => button.querySelector("span")?.textContent ?? ""),
    );

  await page.goto("/workspace/chats/new");
  await expect(navButtons.first()).toContainText("Search");
  // The mock web server starts auth-disabled; interacting like a user lets
  // the throttled auth refresh pick up this session fixture.
  const hydrated = page.waitForResponse((response) =>
    response.url().endsWith("/api/v1/auth/preferences"),
  );
  await sidebar.getByRole("button", { name: /Settings and more/ }).click();
  await page.keyboard.press("Escape");
  await page.evaluate(() =>
    document.dispatchEvent(new Event("visibilitychange")),
  );
  await hydrated;

  await sidebar.getByRole("button", { name: "More", exact: true }).click();
  await page.getByRole("menuitem", { name: "Customize menu" }).click();
  const dialog = page
    .getByRole("dialog")
    .filter({ has: page.getByRole("heading", { name: "Customize menu" }) });
  await expect(dialog).toBeVisible();
  await dialog.evaluate(async (element) => {
    await Promise.allSettled(
      element
        .getAnimations({ subtree: true })
        .map((animation) => animation.finished),
    );
  });
  // Under load the release can land in the gap below the target row and
  // insert after it instead. Retry until the move lands at the top so the
  // account round-trip below starts from the intended layout.
  const firstMovableRow = dialog
    .locator('[data-group="primary"]')
    .getByRole("listitem")
    .filter({ has: page.getByRole("button", { name: /^Reorder / }) })
    .first();
  await expect
    .poll(
      async () => {
        const from = await dialog
          .getByRole("button", { name: "Reorder Capability Center" })
          .boundingBox();
        const to = await dialog
          .getByText("Search", { exact: true })
          .boundingBox();
        if (!from || !to) throw new Error("drag source or target not visible");
        await page.mouse.move(
          from.x + from.width / 2,
          from.y + from.height / 2,
        );
        await page.mouse.down();
        await page.mouse.move(
          from.x + from.width / 2 + 12,
          from.y + from.height / 2 + 12,
          { steps: 4 },
        );
        await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, {
          steps: 12,
        });
        await page.mouse.up();
        return (await firstMovableRow.textContent()) ?? "";
      },
      { intervals: [1000], timeout: 15_000 },
    )
    .toContain("Capability Center");
  await page.keyboard.press("Escape");
  await expect.poll(() => patches.length).toBeGreaterThan(0);
  expect(patches.at(-1)?.nav_layout?.primary[0]).toBe("capabilities");
  await expect(navButtons.first()).toContainText("Capability Center");

  // The layout lives on the account: neither the local blob, the tab outbox
  // nor the SSR cookie is needed to bring it back.
  await page.evaluate(() => {
    localStorage.clear();
    sessionStorage.clear();
  });
  await page.context().clearCookies();
  const patchCount = patches.length;
  await page.reload({ waitUntil: "domcontentloaded" });
  // The reloaded page starts auth-disabled again; refresh the AuthProvider.
  const rehydrated = page.waitForResponse((response) =>
    response.url().endsWith("/api/v1/auth/preferences"),
  );
  await sidebar.getByRole("button", { name: /Settings and more/ }).click();
  await page.keyboard.press("Escape");
  await page.evaluate(() =>
    document.dispatchEvent(new Event("visibilitychange")),
  );
  await rehydrated;
  await expect
    .poll(() => navLabels())
    .toEqual([
      "Capability Center",
      "Search",
      "Chats",
      "Agents",
      "Scheduled tasks",
      "Token usage",
      "More",
    ]);
  // Clearing storage did not seed or re-send anything: the account layout is
  // back and no further patch goes out.
  expect(patches.length).toBe(patchCount);
});
