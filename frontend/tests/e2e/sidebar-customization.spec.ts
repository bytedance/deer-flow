import { expect, test, type Locator, type Page } from "@playwright/test";

import { LOCAL_SETTINGS_KEY } from "../../src/core/settings/local";

import { mockLangGraphAPI } from "./utils/mock-api";

const sidebar = (page: Page) => page.locator("[data-sidebar='sidebar']");
const navButtons = (page: Page) =>
  sidebar(page)
    .locator('[data-workspace-nav="true"]')
    .locator("[data-sidebar='menu-button']");

const LAYOUTS = {
  usageInMore: {
    version: 1,
    primary: ["search", "agents", "scheduled-tasks", "capabilities"],
    more: ["usage"],
  },
  searchInMore: {
    version: 1,
    primary: ["agents", "scheduled-tasks", "usage", "capabilities"],
    more: ["search"],
  },
};

async function seedLayout(page: Page, layout: unknown) {
  await page.addInitScript(
    ([key, value]) => {
      localStorage.setItem(key, JSON.stringify({ navLayout: value }));
    },
    [LOCAL_SETTINGS_KEY, layout] as const,
  );
}

async function navLabels(page: Page): Promise<string[]> {
  return navButtons(page).evaluateAll((buttons) =>
    buttons.map((button) => button.querySelector("span")?.textContent ?? ""),
  );
}

const customizeDialog = (page: Page) =>
  page
    .getByRole("dialog")
    .filter({ has: page.getByRole("heading", { name: "Customize menu" }) });

const customizeScroll = (dialog: Locator) =>
  dialog.locator('[data-slot="customize-scroll"]');

async function scrollCustomizeDialogToEnd(dialog: Locator) {
  await customizeScroll(dialog).evaluate((element) => {
    element.scrollTop = element.scrollHeight;
  });
}

async function openCustomizeDialog(page: Page) {
  await sidebar(page)
    .getByRole("button", { name: "More", exact: true })
    .click();
  await page.getByRole("menuitem", { name: "Customize menu" }).click();
  const dialog = customizeDialog(page);
  await expect(dialog).toBeVisible();
  // The dialog fades and scales in for 200ms. A drop target measured while it
  // is still moving no longer fits the settled layout, so a release meant for
  // a group can land just outside it and be cancelled.
  await dialog.evaluate(async (element) => {
    await Promise.allSettled(
      element
        .getAnimations({ subtree: true })
        .map((animation) => animation.finished),
    );
  });
  return dialog;
}

async function dragByHandle(
  page: Page,
  handle: Locator,
  target: Locator,
): Promise<void> {
  const from = await handle.boundingBox();
  const to = await target.boundingBox();
  if (!from || !to) throw new Error("drag source or target is not visible");
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2);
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
}

test.describe("sidebar customization", () => {
  test("keeps the shipped order and puts More last by default", async ({
    page,
  }) => {
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");

    await expect(navButtons(page).first()).toContainText("Search");
    await expect(navButtons(page).nth(1)).toContainText("Chats");
    await expect(navButtons(page).last()).toContainText("More");
  });

  test("drags an entry into More, hides it from the menu, and survives a reload", async ({
    page,
  }) => {
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");

    const dialog = await openCustomizeDialog(page);
    // Seven rows overflow the dialog's 80vh list body at this viewport, so it
    // scrolls. Releasing near its bottom edge makes dnd-kit auto-scroll the
    // content, which slides the empty More group up out from under a pointer
    // measured before the drag, and the release counts as outside both groups.
    // Scroll to the end first, as a user does to reach More, so the drop
    // target keeps its position.
    await scrollCustomizeDialogToEnd(dialog);
    await dragByHandle(
      page,
      dialog.getByRole("button", { name: "Reorder Token usage" }),
      dialog.locator('[data-group="more"]'),
    );
    await expect(dialog.locator('[data-group="more"]')).toContainText(
      "Token usage",
    );

    await page.keyboard.press("Escape");
    await expect(customizeDialog(page)).toHaveCount(0);
    expect(await navLabels(page)).not.toContain("Token usage");

    await page.reload();
    await expect(navButtons(page).first()).toContainText("Search");
    await expect.poll(() => navLabels(page)).not.toContain("Token usage");

    await sidebar(page)
      .getByRole("button", { name: "More", exact: true })
      .click();
    await expect(
      page.getByRole("menuitem", { name: "Token usage" }),
    ).toBeVisible();
  });

  test("drags an entry back from More into the menu", async ({ page }) => {
    await seedLayout(page, LAYOUTS.usageInMore);
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");
    await expect.poll(() => navLabels(page)).not.toContain("Token usage");

    const dialog = await openCustomizeDialog(page);
    await dragByHandle(
      page,
      dialog.getByRole("button", { name: "Reorder Token usage" }),
      dialog.getByText("Capability Center", { exact: true }),
    );
    await expect(dialog.locator('[data-group="primary"]')).toContainText(
      "Token usage",
    );

    await page.keyboard.press("Escape");
    await expect(customizeDialog(page)).toHaveCount(0);
    await expect.poll(() => navLabels(page)).toContain("Token usage");
  });

  test("reorders entries inside the menu group", async ({ page }) => {
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");

    const dialog = await openCustomizeDialog(page);
    await dragByHandle(
      page,
      dialog.getByRole("button", { name: "Reorder Capability Center" }),
      dialog.getByText("Search", { exact: true }),
    );

    await page.keyboard.press("Escape");
    await expect(customizeDialog(page)).toHaveCount(0);
    await expect
      .poll(() => navLabels(page))
      .toEqual([
        "Capability Center",
        "Search",
        "Chats",
        "Agents",
        "Scheduled tasks",
        "Token usage",
        "More",
      ]);
  });

  test("keeps a downward same-group gap drop where the pointer was released", async ({
    page,
  }) => {
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");

    const dialog = await openCustomizeDialog(page);
    const primaryGroup = dialog.locator('[data-group="primary"]');
    const chatsRow = primaryGroup
      .getByRole("listitem")
      .filter({ hasText: "Chats" });
    const agentsRow = primaryGroup
      .getByRole("listitem")
      .filter({ hasText: "Agents" });
    const handle = dialog.getByRole("button", { name: "Reorder Search" });
    const handleBox = await handle.boundingBox();
    const chatsBox = await chatsRow.boundingBox();
    const agentsBox = await agentsRow.boundingBox();
    if (!handleBox || !chatsBox || !agentsBox)
      throw new Error("drag source or target rows are not visible");

    await page.mouse.move(
      handleBox.x + handleBox.width / 2,
      handleBox.y + handleBox.height / 2,
    );
    await page.mouse.down();
    await page.mouse.move(
      handleBox.x + handleBox.width / 2 + 12,
      handleBox.y + handleBox.height / 2 + 12,
      { steps: 4 },
    );
    // Release in the gap between Chats and Agents, not on either row: the
    // collision names Agents, but Search must land before it, not after.
    await page.mouse.move(
      chatsBox.x + chatsBox.width / 2,
      (chatsBox.y + chatsBox.height + agentsBox.y) / 2,
      { steps: 12 },
    );
    await page.mouse.up();

    await expect(primaryGroup.getByRole("listitem")).toHaveText([
      /New chat/,
      "Chats",
      "Search",
      "Agents",
      "Scheduled tasks",
      "Token usage",
      "Capability Center",
    ]);

    await page.keyboard.press("Escape");
    await expect(customizeDialog(page)).toHaveCount(0);
    await expect
      .poll(() => navLabels(page))
      .toEqual([
        "Chats",
        "Search",
        "Agents",
        "Scheduled tasks",
        "Token usage",
        "Capability Center",
        "More",
      ]);
  });

  test("navigates to an entry that was moved into More", async ({ page }) => {
    await seedLayout(page, LAYOUTS.usageInMore);
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");
    await expect.poll(() => navLabels(page)).not.toContain("Token usage");

    await sidebar(page)
      .getByRole("button", { name: "More", exact: true })
      .click();
    await page.getByRole("menuitem", { name: "Token usage" }).click();

    await expect(page).toHaveURL(/\/workspace\/usage/);
  });

  test("navigates to scheduled tasks from More", async ({ page }) => {
    await seedLayout(page, {
      version: 1,
      primary: ["search", "agents", "usage", "capabilities"],
      more: ["scheduled-tasks"],
    });
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");
    await expect.poll(() => navLabels(page)).not.toContain("Scheduled tasks");

    await sidebar(page)
      .getByRole("button", { name: "More", exact: true })
      .click();
    await page.getByRole("menuitem", { name: "Scheduled tasks" }).click();

    await expect(page).toHaveURL(/\/workspace\/scheduled-tasks/);
  });

  test("shows a disabled entry in More as greyed out with its reason", async ({
    page,
  }) => {
    await seedLayout(page, {
      version: 1,
      primary: ["search", "scheduled-tasks", "usage", "capabilities"],
      more: ["agents"],
    });
    mockLangGraphAPI(page, {
      threads: [],
      features: { agentsApiEnabled: false },
    });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");
    await expect.poll(() => navLabels(page)).not.toContain("Agents");

    await sidebar(page)
      .getByRole("button", { name: "More", exact: true })
      .click();
    const agents = page.getByRole("menuitem", {
      name: "Agents",
      exact: true,
    });
    await expect(agents).toHaveAttribute("aria-disabled", "true");
    await expect(agents).toHaveClass(/text-muted-foreground\/50/);

    await agents.hover();
    await expect(page.getByRole("tooltip")).toContainText(
      "Feature not enabled",
    );
  });

  test("greys out a feature-disabled entry in the customization dialog", async ({
    page,
  }) => {
    mockLangGraphAPI(page, {
      threads: [],
      features: { agentsApiEnabled: false },
    });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");

    const dialog = await openCustomizeDialog(page);
    const agents = dialog.getByText("Agents", { exact: true });
    await expect(agents).toHaveClass(/text-muted-foreground\/50/);
    // The grip stays keyboard-draggable, so its description keeps dnd-kit's
    // instructions next to the disabled reason instead of replacing them.
    const grip = dialog.getByRole("button", { name: "Reorder Agents" });
    const descriptionIds = ((await grip.getAttribute("aria-describedby")) ?? "")
      .split(" ")
      .filter(Boolean);
    expect(descriptionIds).toContain("agents-dialog-disabled-reason");
    expect(descriptionIds.length).toBeGreaterThan(1);
    for (const id of descriptionIds) {
      await expect(page.locator(`[id="${id}"]`)).toHaveCount(1);
    }
    await agents.hover();
    await expect(page.getByRole("tooltip")).toContainText(
      "Feature not enabled",
    );
  });

  test("moves an entry into the menu before the hovered row", async ({
    page,
  }) => {
    await seedLayout(page, LAYOUTS.usageInMore);
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");
    await expect.poll(() => navLabels(page)).not.toContain("Token usage");

    const dialog = await openCustomizeDialog(page);
    await dragByHandle(
      page,
      dialog.getByRole("button", { name: "Reorder Token usage" }),
      dialog.getByText("Chats", { exact: true }),
    );

    await page.keyboard.press("Escape");
    await expect(customizeDialog(page)).toHaveCount(0);
    await expect
      .poll(() => navLabels(page))
      .toEqual([
        "Search",
        "Token usage",
        "Chats",
        "Agents",
        "Scheduled tasks",
        "Capability Center",
        "More",
      ]);
  });

  test("moves an entry into a non-empty More at the drop position", async ({
    page,
  }) => {
    await seedLayout(page, LAYOUTS.usageInMore);
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");
    await expect.poll(() => navLabels(page)).not.toContain("Token usage");

    const dialog = await openCustomizeDialog(page);
    await dragByHandle(
      page,
      dialog.getByRole("button", { name: "Reorder Search" }),
      dialog.getByText("Token usage", { exact: true }),
    );
    await expect(
      dialog.locator('[data-group="more"]').getByRole("listitem"),
    ).toHaveText(["Search", "Token usage"]);

    await page.keyboard.press("Escape");
    await expect(customizeDialog(page)).toHaveCount(0);
    expect(await navLabels(page)).not.toContain("Search");

    await sidebar(page)
      .getByRole("button", { name: "More", exact: true })
      .click();
    await expect(page.getByRole("menuitem").nth(0)).toContainText("Search");
    await expect(page.getByRole("menuitem").nth(1)).toContainText(
      "Token usage",
    );
  });

  test("drops a keyboard-moved row at the tied row, not at More's end", async ({
    page,
  }) => {
    // Three rows in More put the group's center on the middle row (Chats), so
    // closestCenter ties the row with the group. One ArrowDown must save the
    // slot between Chats and Agents instead of appending after Agents. Seed
    // only when the key is absent: this test reloads, and the init script
    // runs again on the reload where it must keep the saved layout.
    await page.addInitScript(
      ([key, value]) => {
        if (localStorage.getItem(key) === null) {
          localStorage.setItem(key, JSON.stringify({ navLayout: value }));
        }
      },
      [
        LOCAL_SETTINGS_KEY,
        {
          version: 1,
          primary: ["scheduled-tasks", "usage", "capabilities"],
          more: ["search", "chats", "agents"],
        },
      ] as const,
    );
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).last()).toContainText("More");

    const dialog = await openCustomizeDialog(page);
    const moreRows = dialog
      .locator('[data-group="more"]')
      .getByRole("listitem");
    await expect(moreRows).toHaveText(["Search", "Chats", "Agents"]);

    const handle = dialog.getByRole("button", { name: "Reorder Search" });
    await handle.focus();
    // Each key press starts a new dnd-kit state. Wait for its live-region
    // announcement before the next key so the arrow key is not swallowed
    // while the drag is still activating.
    const announcement = (text: string) =>
      page.locator('[aria-live], [role="status"]').filter({ hasText: text });
    await page.keyboard.press("Space");
    await expect(announcement("Picked up Search.").first()).toBeAttached();
    // The keyboard sensor attaches its navigation listener in a macrotask
    // after activation; an ArrowDown sent before that is dropped. The
    // announcement renders first, so wait one timer turn before the arrow.
    await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 0)));
    await page.keyboard.press("ArrowDown");
    await expect(
      announcement("Moved Search over Chats.").first(),
    ).toBeAttached();
    await page.keyboard.press("Space");
    await expect(
      announcement("Dropped Search in the More group.").first(),
    ).toBeAttached();
    await expect(moreRows).toHaveText(["Chats", "Search", "Agents"]);

    await page.keyboard.press("Escape");
    await expect(customizeDialog(page)).toHaveCount(0);
    await page.reload();
    await expect(navButtons(page).last()).toContainText("More");

    // The reload proves the saved slot, not just the open dialog's state.
    await sidebar(page)
      .getByRole("button", { name: "More", exact: true })
      .click();
    await expect(page.getByRole("menuitem").nth(0)).toContainText("Chats");
    await expect(page.getByRole("menuitem").nth(1)).toContainText("Search");
    await expect(page.getByRole("menuitem").nth(2)).toContainText("Agents");
  });

  test("leaves the layout unchanged when a keyboard drag is cancelled", async ({
    page,
  }) => {
    await seedLayout(page, LAYOUTS.usageInMore);
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");
    await expect.poll(() => navLabels(page)).not.toContain("Token usage");

    const dialog = await openCustomizeDialog(page);
    const handle = dialog.getByRole("button", {
      name: "Reorder Token usage",
    });
    const announcement = (text: string) =>
      page.locator('[aria-live], [role="status"]').filter({ hasText: text });
    await handle.focus();
    await page.keyboard.press("Space");
    await expect(announcement("Picked up Token usage.").first()).toBeAttached();
    // The keyboard sensor attaches its navigation listener in a macrotask
    // after activation, so wait one timer turn before sending keys.
    await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 0)));
    await page.keyboard.press("ArrowUp");
    await page.keyboard.press("Escape");

    // Escape cancels the drag and must leave the editor open; otherwise the
    // user has to reopen it to continue editing.
    await expect(
      announcement("Dragging Token usage was cancelled.").first(),
    ).toBeAttached();
    await expect(customizeDialog(page)).toHaveCount(1);
    await expect(handle).toBeVisible();
    // With no drag in progress, Escape dismisses the dialog as usual.
    await page.keyboard.press("Escape");
    await expect(customizeDialog(page)).toHaveCount(0);
    expect(await navLabels(page)).not.toContain("Token usage");
    const stored = await page.evaluate(
      (key) => localStorage.getItem(key),
      LOCAL_SETTINGS_KEY,
    );
    expect(stored).toContain('"more":["usage"]');
  });

  test("cancels a pointer drop outside the menu groups", async ({ page }) => {
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");

    const dialog = await openCustomizeDialog(page);
    const primaryGroup = dialog.locator('[data-group="primary"]');
    const chatsRow = primaryGroup
      .getByRole("listitem")
      .filter({ hasText: "Chats" });
    const usageRow = primaryGroup
      .getByRole("listitem")
      .filter({ hasText: "Token usage" });
    const handle = dialog.getByRole("button", { name: "Reorder Chats" });
    const chatsRowBox = await chatsRow.boundingBox();
    const usageRowBox = await usageRow.boundingBox();
    const handleBox = await handle.boundingBox();
    const dialogBox = await dialog.boundingBox();
    const moreBox = await dialog.locator('[data-group="more"]').boundingBox();
    if (!chatsRowBox || !usageRowBox || !handleBox || !dialogBox || !moreBox)
      throw new Error("drag source, dialog or More group is not visible");

    await page.mouse.move(
      handleBox.x + handleBox.width / 2,
      handleBox.y + handleBox.height / 2,
    );
    await page.mouse.down();
    await page.mouse.move(
      handleBox.x + handleBox.width / 2 + 12,
      handleBox.y + handleBox.height / 2 + 12,
      { steps: 4 },
    );
    // Drag diagonally to the right over Token usage (still inside primary so
    // the sortable transform is active): the row must move vertically while
    // staying locked to the vertical axis with no horizontal overflow.
    await page.mouse.move(
      usageRowBox.x + usageRowBox.width - 12,
      usageRowBox.y + usageRowBox.height / 2,
      { steps: 8 },
    );
    const draggedBox = await chatsRow.boundingBox();
    if (!draggedBox) throw new Error("dragged row is not visible");
    expect(Math.abs(draggedBox.x - chatsRowBox.x)).toBeLessThanOrEqual(1);
    expect(draggedBox.y).toBeGreaterThan(chatsRowBox.y + 40);
    const horizontalOverflow = await customizeScroll(dialog).evaluate(
      (element) => element.scrollWidth - element.clientWidth,
    );
    expect(horizontalOverflow).toBeLessThanOrEqual(0);

    // Release on the dialog padding to the right of both groups, at the
    // height of More: the nearest droppable would take the row without the
    // group-bounded collision check.
    await page.mouse.move(
      dialogBox.x + dialogBox.width - 6,
      moreBox.y + moreBox.height / 2,
      { steps: 12 },
    );
    await page.mouse.up();

    await expect(dialog.locator('[data-group="primary"]')).toContainText(
      "Chats",
    );

    await page.keyboard.press("Escape");
    await expect(customizeDialog(page)).toHaveCount(0);

    // The cancelled drop is not persisted: a reload keeps the shipped order.
    await page.reload();
    await expect(navButtons(page).first()).toContainText("Search");
    expect(await navLabels(page)).toEqual([
      "Search",
      "Chats",
      "Agents",
      "Scheduled tasks",
      "Token usage",
      "Capability Center",
      "More",
    ]);
  });

  test("cancels a backdrop release above a scrolled dialog", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1000, height: 520 });
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");

    const dialog = await openCustomizeDialog(page);
    // Scroll to the end so the menu group's rect extends above the dialog.
    await scrollCustomizeDialogToEnd(dialog);
    const handle = dialog.getByRole("button", {
      name: "Reorder Capability Center",
    });
    const handleBox = await handle.boundingBox();
    const dialogBox = await dialog.boundingBox();
    if (!handleBox || !dialogBox)
      throw new Error("drag source or dialog is not visible");

    await page.mouse.move(
      handleBox.x + handleBox.width / 2,
      handleBox.y + handleBox.height / 2,
    );
    await page.mouse.down();
    await page.mouse.move(
      handleBox.x + handleBox.width / 2 + 12,
      handleBox.y + handleBox.height / 2 + 12,
      { steps: 4 },
    );
    // Release on the overlay above the dialog. The scrolled menu group's
    // measured rect reaches this height, but the dialog clips it away, so
    // the drop must cancel instead of saving the entry first.
    await page.mouse.move(dialogBox.x + dialogBox.width / 2, dialogBox.y - 15, {
      steps: 12,
    });
    await page.mouse.up();

    await page.keyboard.press("Escape");
    await expect(customizeDialog(page)).toHaveCount(0);

    await page.reload();
    await expect(navButtons(page).first()).toContainText("Search");
    expect(await navLabels(page)).toEqual([
      "Search",
      "Chats",
      "Agents",
      "Scheduled tasks",
      "Token usage",
      "Capability Center",
      "More",
    ]);
  });

  test("keeps the close button reachable while the list scrolls", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1000, height: 520 });
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");

    const dialog = await openCustomizeDialog(page);
    await scrollCustomizeDialogToEnd(dialog);
    expect(
      await customizeScroll(dialog).evaluate((element) => element.scrollTop),
    ).toBeGreaterThan(0);

    // The close button is a child of the dialog, not of the scrolling list
    // body, so it stays inside the viewport after the rows scroll under it.
    const close = dialog.getByRole("button", { name: "Close" });
    await expect(close).toBeInViewport();
    await close.click();
    await expect(customizeDialog(page)).toHaveCount(0);
  });

  test("drops onto the row under the pointer, not the enclosing group", async ({
    page,
  }) => {
    await seedLayout(page, {
      version: 1,
      primary: ["search", "chats", "scheduled-tasks", "capabilities"],
      more: ["usage", "agents"],
    });
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");

    const dialog = await openCustomizeDialog(page);
    const moreGroup = dialog.locator('[data-group="more"]');
    const usageRow = moreGroup
      .getByRole("listitem")
      .filter({ hasText: "Token usage" });
    const handle = dialog.getByRole("button", { name: "Reorder Chats" });
    const handleBox = await handle.boundingBox();
    const usageBox = await usageRow.boundingBox();
    if (!handleBox || !usageBox)
      throw new Error("drag source or target is not visible");

    await page.mouse.move(
      handleBox.x + handleBox.width / 2,
      handleBox.y + handleBox.height / 2,
    );
    await page.mouse.down();
    await page.mouse.move(
      handleBox.x + handleBox.width / 2 + 12,
      handleBox.y + handleBox.height / 2 + 12,
      { steps: 4 },
    );
    // The lower part of Token usage is inside the row but nearer the More
    // group's center: a nearest-droppable check would pick the group and
    // append Chats after Agents.
    await page.mouse.move(
      usageBox.x + usageBox.width / 2,
      usageBox.y + usageBox.height - 2,
      { steps: 12 },
    );
    await page.mouse.up();

    await expect(moreGroup.getByRole("listitem")).toHaveText([
      "Chats",
      "Token usage",
      "Agents",
    ]);

    // The drop is saved in the row's position, not at the end of the group.
    await page.keyboard.press("Escape");
    await expect(customizeDialog(page)).toHaveCount(0);
    await sidebar(page)
      .getByRole("button", { name: "More", exact: true })
      .click();
    await expect(page.getByRole("menuitem").nth(0)).toContainText("Chats");
    await expect(page.getByRole("menuitem").nth(1)).toContainText(
      "Token usage",
    );
    await expect(page.getByRole("menuitem").nth(2)).toContainText("Agents");
  });

  test("keeps keyboard focus on the moved row", async ({ page }) => {
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");

    const dialog = await openCustomizeDialog(page);
    await dialog.getByRole("button", { name: "Move Chats to More" }).focus();
    await page.keyboard.press("Enter");

    const movedChats = dialog.getByRole("button", {
      name: "Move Chats to the main menu",
    });
    await expect(movedChats).toBeFocused();
    await expect(dialog.locator('[data-group="more"]')).toContainText("Chats");

    // The next keyboard action continues from the moved row.
    await page.keyboard.press("Shift+Tab");
    await expect(
      dialog.getByRole("button", { name: "Reorder Chats" }),
    ).toBeFocused();
  });

  test("returns keyboard focus to More after closing the customization dialog", async ({
    page,
  }) => {
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");

    // The shared helper clicks the More menu; what this test covers is where
    // focus lands after dismissal.
    const dialog = await openCustomizeDialog(page);
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    await expect(
      sidebar(page).getByRole("button", { name: "More", exact: true }),
    ).toBeFocused();
  });

  test("keeps Cmd+K working after search is moved into More", async ({
    page,
  }) => {
    await seedLayout(page, LAYOUTS.searchInMore);
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Chats");
    await expect.poll(() => navLabels(page)).not.toContain("Search");

    await page.keyboard.press("Control+K");
    await expect(
      page.getByRole("dialog").getByRole("combobox", {
        name: "Search conversations",
      }),
    ).toBeVisible();
  });

  test("opens the customization dialog from the mobile drawer with More menu inside the viewport", async ({
    page,
  }) => {
    await seedLayout(page, LAYOUTS.usageInMore);
    mockLangGraphAPI(page, { threads: [] });

    for (const viewport of [
      { width: 390, height: 844 },
      { width: 320, height: 640 },
    ]) {
      await page.setViewportSize(viewport);
      await page.goto("/workspace/chats/new");

      const drawer = page.locator(
        "[data-mobile='true'][data-sidebar='sidebar']",
      );
      const toggle = page.getByRole("button", {
        name: "Toggle Sidebar",
        exact: true,
      });
      // The trigger is server-rendered, so a click before hydration does
      // nothing. Retry until the drawer actually opens.
      await expect(async () => {
        if (!(await drawer.isVisible())) {
          await toggle.click();
        }
        await expect(drawer).toBeVisible({ timeout: 1_000 });
      }).toPass({ timeout: 15_000 });
      await expect(
        drawer.getByRole("link", { name: "Chats", exact: true }),
      ).toBeVisible();

      await drawer.getByRole("button", { name: "More", exact: true }).click();
      const menu = page.getByRole("menu");
      await expect(menu).toBeVisible();
      await menu.evaluate(async (element) => {
        await Promise.allSettled(
          element
            .getAnimations({ subtree: true })
            .map((animation) => animation.finished),
        );
      });
      const menuBox = await menu.boundingBox();
      if (!menuBox) throw new Error("More dropdown menu is not visible");
      expect(menuBox.x).toBeGreaterThanOrEqual(0);
      expect(menuBox.x + menuBox.width).toBeLessThanOrEqual(viewport.width);
      expect(menuBox.y).toBeGreaterThanOrEqual(0);
      expect(menuBox.y + menuBox.height).toBeLessThanOrEqual(viewport.height);

      // Both a collapsed entry label and Customize menu must fit completely
      // inside the narrow viewport rather than being clipped past the right edge.
      for (const name of ["Token usage", "Customize menu"]) {
        const item = menu.getByRole("menuitem", { name });
        await expect(item).toBeVisible();
        const labelBox = await item.locator("span").boundingBox();
        if (!labelBox) throw new Error(`${name} label is not visible`);
        expect(labelBox.x).toBeGreaterThanOrEqual(0);
        expect(labelBox.x + labelBox.width).toBeLessThanOrEqual(viewport.width);
      }

      await menu.getByRole("menuitem", { name: "Customize menu" }).click();

      const dialog = customizeDialog(page);
      await expect(dialog).toBeVisible();
      await dialog.evaluate(async (element) => {
        await Promise.allSettled(
          element
            .getAnimations({ subtree: true })
            .map((animation) => animation.finished),
        );
      });
      const dialogBox = await dialog.boundingBox();
      if (!dialogBox) throw new Error("Customize dialog is not visible");
      expect(dialogBox.x).toBeGreaterThanOrEqual(0);
      expect(dialogBox.x + dialogBox.width).toBeLessThanOrEqual(viewport.width);
      await expect(dialog.getByText("New chat", { exact: true })).toBeVisible();
      await expect(dialog.getByText("Chats", { exact: true })).toBeVisible();

      await dialog.getByRole("button", { name: "Close" }).click();
      await expect(customizeDialog(page)).toHaveCount(0);
    }
  });

  test("ignores horizontal arrow keys and upward jumps past the first row during keyboard drag", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1200, height: 900 });
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");

    const dialog = await openCustomizeDialog(page);
    const announcement = (text: string) =>
      page.locator('[aria-live], [role="status"]').filter({ hasText: text });

    const expectedPrimary = [
      "Search",
      "Chats",
      "Agents",
      "Scheduled tasks",
      "Token usage",
      "Capability Center",
      "More",
    ];

    // Both Chats (near the top) and Token usage (near the bottom) previously
    // jumped to unrelated positions when pressing ArrowLeft because the padded
    // group containers sat 4px left of every row. Run ArrowLeft and ArrowRight
    // in separate drop cycles so symmetric movement cannot cancel itself out.
    for (const label of ["Chats", "Token usage"]) {
      const handle = dialog.getByRole("button", { name: `Reorder ${label}` });
      for (const key of ["ArrowLeft", "ArrowRight"] as const) {
        await handle.focus();
        await page.keyboard.press("Space");
        await expect(
          announcement(`Picked up ${label}.`).first(),
        ).toBeAttached();
        await page.evaluate(
          () => new Promise((resolve) => setTimeout(resolve, 0)),
        );
        await page.keyboard.press(key);
        await page.keyboard.press("Space");
        await expect(
          announcement(`Dropped ${label} in its original position.`).first(),
        ).toBeAttached();
      }
    }

    // Pressing ArrowUp on the first configurable row must also leave it first
    // instead of targeting the enclosing group's padding above New chat.
    const searchHandle = dialog.getByRole("button", { name: "Reorder Search" });
    await searchHandle.focus();
    await page.keyboard.press("Space");
    await expect(announcement("Picked up Search.").first()).toBeAttached();
    await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 0)));
    await page.keyboard.press("ArrowUp");
    await page.keyboard.press("Space");
    await expect(
      announcement("Dropped Search in its original position.").first(),
    ).toBeAttached();

    await expect(dialog.locator('[data-group="more"]')).toContainText(
      "Drag entries here to hide them under More.",
    );

    await dialog.getByRole("button", { name: "Close" }).click();
    await expect(customizeDialog(page)).toHaveCount(0);
    await page.reload();
    await expect(navButtons(page).first()).toContainText("Search");
    expect(await navLabels(page)).toEqual(expectedPrimary);
  });

  test("applies another tab's layout change after cancelling a keyboard drag", async ({
    page,
    context,
  }) => {
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");

    const tabB = await context.newPage();
    try {
      mockLangGraphAPI(tabB, { threads: [] });
      await tabB.goto("/workspace/chats/new");
      await expect(navButtons(tabB).first()).toContainText("Search");

      const dialogA = await openCustomizeDialog(page);
      const dialogB = await openCustomizeDialog(tabB);

      const announcement = (text: string) =>
        page.locator('[aria-live], [role="status"]').filter({ hasText: text });
      const searchGrip = dialogA.getByRole("button", {
        name: "Reorder Search",
      });
      await searchGrip.focus();
      await page.keyboard.press("Space");
      await expect(announcement("Picked up Search.").first()).toBeAttached();
      await page.evaluate(
        () => new Promise((resolve) => setTimeout(resolve, 0)),
      );
      await page.keyboard.press("ArrowDown");
      await expect(
        announcement("Moved Search over Chats.").first(),
      ).toBeAttached();

      // Another tab updates the layout while Tab A's same-group drag is active.
      await dialogB
        .getByRole("button", { name: "Move Token usage to More" })
        .click();
      await expect(
        dialogB.locator('[data-group="more"]').getByRole("listitem"),
      ).toHaveText(["Token usage"]);
      await expect.poll(() => navLabels(page)).not.toContain("Token usage");
      // The dialog must hold Tab B's change while the drag is still active.
      await expect(dialogA.locator('[data-group="more"]')).not.toContainText(
        "Token usage",
      );

      // Cancelling the drag in Tab A must reconcile Tab B's pending layout
      // immediately even though `dropTarget` was already null.
      await page.keyboard.press("Escape");
      await expect(
        announcement("Dragging Search was cancelled.").first(),
      ).toBeAttached();
      await expect(customizeDialog(page)).toHaveCount(1);
      await expect(
        dialogA.locator('[data-group="more"]').getByRole("listitem"),
      ).toHaveText(["Token usage"]);

      // A follow-up edit in Tab A builds on Tab B's change instead of erasing it.
      await dialogA.getByRole("button", { name: "Move Chats to More" }).click();
      await expect(
        dialogA.locator('[data-group="more"]').getByRole("listitem"),
      ).toHaveText(["Token usage", "Chats"]);

      await dialogA.getByRole("button", { name: "Close" }).click();
      await expect(customizeDialog(page)).toHaveCount(0);
      await page.reload();
      await expect(navButtons(page).last()).toContainText("More");

      await sidebar(page)
        .getByRole("button", { name: "More", exact: true })
        .click();
      await expect(page.getByRole("menuitem").nth(0)).toContainText(
        "Token usage",
      );
      await expect(page.getByRole("menuitem").nth(1)).toContainText("Chats");
    } finally {
      await tabB.close();
    }
  });

  test("applies another tab's layout change after releasing a pointer drag outside the groups", async ({
    page,
    context,
  }) => {
    mockLangGraphAPI(page, { threads: [] });
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");

    const tabB = await context.newPage();
    try {
      mockLangGraphAPI(tabB, { threads: [] });
      await tabB.goto("/workspace/chats/new");
      await expect(navButtons(tabB).first()).toContainText("Search");

      const dialogA = await openCustomizeDialog(page);
      const dialogB = await openCustomizeDialog(tabB);

      const announcement = (text: string) =>
        page.locator('[aria-live], [role="status"]').filter({ hasText: text });
      const handle = dialogA.getByRole("button", { name: "Reorder Search" });
      const handleBox = await handle.boundingBox();
      const dialogBox = await dialogA.boundingBox();
      const moreBox = await dialogA
        .locator('[data-group="more"]')
        .boundingBox();
      if (!handleBox || !dialogBox || !moreBox) {
        throw new Error("drag source, dialog or More group is not visible");
      }

      await page.mouse.move(
        handleBox.x + handleBox.width / 2,
        handleBox.y + handleBox.height / 2,
      );
      await page.mouse.down();
      await page.mouse.move(
        handleBox.x + handleBox.width / 2 + 12,
        handleBox.y + handleBox.height / 2 + 12,
        { steps: 4 },
      );
      await expect(announcement("Picked up Search.").first()).toBeAttached();
      // Move outside both groups so `over` and `dropTarget` are null on release.
      await page.mouse.move(
        dialogBox.x + dialogBox.width - 6,
        moreBox.y + moreBox.height / 2,
        { steps: 12 },
      );

      await dialogB
        .getByRole("button", { name: "Move Token usage to More" })
        .click();
      await expect(
        dialogB.locator('[data-group="more"]').getByRole("listitem"),
      ).toHaveText(["Token usage"]);
      await expect.poll(() => navLabels(page)).not.toContain("Token usage");
      // Confirm the active pointer drag is holding Tab B's layout before the
      // outside-group (`!over`) release reconciles it.
      await expect(dialogA.locator('[data-group="more"]')).not.toContainText(
        "Token usage",
      );

      await page.mouse.up();

      await expect(
        dialogA.locator('[data-group="more"]').getByRole("listitem"),
      ).toHaveText(["Token usage"]);

      await dialogA.getByRole("button", { name: "Move Chats to More" }).click();
      await expect(
        dialogA.locator('[data-group="more"]').getByRole("listitem"),
      ).toHaveText(["Token usage", "Chats"]);

      await dialogA.getByRole("button", { name: "Close" }).click();
      await expect(customizeDialog(page)).toHaveCount(0);
      await page.reload();
      await expect(navButtons(page).last()).toContainText("More");

      await sidebar(page)
        .getByRole("button", { name: "More", exact: true })
        .click();
      await expect(page.getByRole("menuitem").nth(0)).toContainText(
        "Token usage",
      );
      await expect(page.getByRole("menuitem").nth(1)).toContainText("Chats");
    } finally {
      await tabB.close();
    }
  });

  test.describe("collapsed rail on short touch screens", () => {
    test.use({ hasTouch: true });

    test("scrolls the collapsed rail so More is visible and opens Customize menu", async ({
      page,
      context,
      baseURL,
    }) => {
      await context.addCookies([
        { name: "sidebar_state", value: "false", url: baseURL! },
      ]);
      await page.setViewportSize({ width: 740, height: 360 });
      mockLangGraphAPI(page, { threads: [] });
      await page.goto("/workspace/chats/new");

      const rail = page.locator(
        "[data-sidebar='sidebar'][data-collapsible='icon']:visible",
      );
      await expect(page.getByRole("textbox").first()).toBeVisible();
      await expect(rail).toBeVisible();
      const railContent = rail.locator("[data-sidebar='content']");
      const moreButton = rail.getByRole("button", {
        name: "More",
        exact: true,
      });
      await expect(
        rail.locator(
          '[data-workspace-nav="true"] [data-sidebar="menu-button"]',
        ),
      ).toHaveCount(7);
      await expect(moreButton).toBeAttached();

      // At 740x360 with the default menu, the icon rail overflows vertically
      // and must allow vertical scrolling without horizontal overflow.
      const overflowState = await railContent.evaluate((el) => {
        const style = getComputedStyle(el);
        return {
          overflowX: style.overflowX,
          overflowY: style.overflowY,
          scrollHeight: el.scrollHeight,
          clientHeight: el.clientHeight,
        };
      });
      expect(overflowState.overflowY).toBe("auto");
      expect(overflowState.overflowX).toBe("hidden");
      expect(overflowState.scrollHeight).toBeGreaterThan(
        overflowState.clientHeight,
      );

      // Swipe upward on the collapsed rail to bring More into the visible clip.
      const contentBox = await railContent.boundingBox();
      if (!contentBox) throw new Error("collapsed rail content is not visible");
      const cdp = await context.newCDPSession(page);
      try {
        const swipeX = contentBox.x + contentBox.width / 2;
        const startY = contentBox.y + contentBox.height - 20;
        const endY = contentBox.y + 40;
        await cdp.send("Input.dispatchTouchEvent", {
          type: "touchStart",
          touchPoints: [{ x: swipeX, y: startY }],
        });
        for (let step = 1; step <= 8; step += 1) {
          const y = startY + ((endY - startY) * step) / 8;
          await cdp.send("Input.dispatchTouchEvent", {
            type: "touchMove",
            touchPoints: [{ x: swipeX, y }],
          });
        }
        await cdp.send("Input.dispatchTouchEvent", {
          type: "touchEnd",
          touchPoints: [],
        });
      } finally {
        await cdp.detach();
      }

      // Wait for the compositor scroll/fling to settle so More and its icon
      // sit completely inside the visible rail clip, then verify hit-testing
      // the icon center lands on More rather than the footer.
      await expect
        .poll(async () => {
          const scrollTop = await railContent.evaluate((el) => el.scrollTop);
          const moreBox = await moreButton.boundingBox();
          const iconBox = await moreButton.locator("svg").boundingBox();
          if (!moreBox || !iconBox || scrollTop <= 0) return false;
          return (
            moreBox.y >= contentBox.y - 1 &&
            moreBox.y + moreBox.height <=
              contentBox.y + contentBox.height + 1 &&
            iconBox.y >= contentBox.y &&
            iconBox.y + iconBox.height <= contentBox.y + contentBox.height &&
            iconBox.x >= contentBox.x &&
            iconBox.x + iconBox.width <= contentBox.x + contentBox.width
          );
        })
        .toBe(true);

      const iconBox = await moreButton.locator("svg").boundingBox();
      if (!iconBox) {
        throw new Error("More icon is not visible");
      }

      const hitsMore = await page.evaluate(
        ({ x, y }) => {
          const hit = document.elementFromPoint(x, y);
          const button = hit?.closest("button");
          return button?.textContent?.trim() === "More";
        },
        {
          x: iconBox.x + iconBox.width / 2,
          y: iconBox.y + iconBox.height / 2,
        },
      );
      expect(hitsMore).toBe(true);

      const moreBox = await moreButton.boundingBox();
      if (!moreBox) throw new Error("More button is not visible");

      await moreButton.tap();
      const menu = page.getByRole("menu");
      await expect(menu).toBeVisible();
      // Wait for the menu's open slide/zoom animation to settle, then verify it
      // opens to the right of the icon rail button and stays inside 740x360.
      await expect
        .poll(async () => {
          const box = await menu.boundingBox();
          if (!box) return false;
          return (
            box.x >= moreBox.x + moreBox.width &&
            box.x + box.width <= 740 &&
            box.y >= 0 &&
            box.y + box.height <= 360
          );
        })
        .toBe(true);

      const customizeItem = menu.getByRole("menuitem", {
        name: "Customize menu",
      });
      await expect(customizeItem).toBeVisible();
      await customizeItem.tap();

      const dialog = customizeDialog(page);
      await expect(dialog).toBeVisible();
      await expect(dialog.getByText("Chats", { exact: true })).toBeVisible();
    });
  });
});

test.describe("sidebar customization against an older Gateway", () => {
  test("keeps the layout in this browser and never patches the unknown field", async ({
    page,
  }) => {
    mockLangGraphAPI(page, { threads: [] });
    const owner = "00000000-0000-0000-0000-000000000027";
    const patches: unknown[] = [];
    await page.route("**/api/v1/auth/me", (route) =>
      route.fulfill({
        json: {
          id: owner,
          email: "old-gateway@example.com",
          system_role: "admin",
          needs_setup: false,
        },
      }),
    );
    await page.route("**/api/v1/auth/preferences", async (route) => {
      if (route.request().method() === "PATCH") {
        const patch = route.request().postDataJSON() as Record<string, unknown>;
        patches.push(patch);
        // The real older Gateway rejects unknown fields with 422, which the
        // outbox would retry forever; a layout edit must never reach it.
        if ("nav_layout" in patch) {
          await route.fulfill({ status: 422 });
        } else {
          await route.fulfill({ status: 204 });
        }
      } else {
        // No nav_layout key: this Gateway predates account layout support.
        await route.fulfill({
          json: {
            notification_enabled: null,
            model_name: null,
            mode: null,
            reasoning_effort: null,
            locale: "en-US",
          },
        });
      }
    });

    // The auth refresh is throttled; interacting like a user (opening a
    // dialog) lets the session fixture replace the auth-disabled user.
    await page.goto("/workspace/chats/new");
    await expect(navButtons(page).first()).toContainText("Search");
    const hydrated = page.waitForResponse((response) =>
      response.url().endsWith("/api/v1/auth/preferences"),
    );
    await sidebar(page)
      .getByRole("button", { name: /Settings and more/ })
      .click();
    await page.keyboard.press("Escape");
    await page.evaluate(() =>
      document.dispatchEvent(new Event("visibilitychange")),
    );
    await hydrated;

    const dialog = await openCustomizeDialog(page);
    // The locked New chat row is also a listitem; only movable rows carry a
    // reorder handle.
    const firstMovableRow = dialog
      .locator('[data-group="primary"]')
      .getByRole("listitem")
      .filter({ has: page.getByRole("button", { name: /^Reorder / }) })
      .first();
    // Under load the release can land in the gap below the target row and
    // insert after it instead. Retry until the move lands at the top; what
    // this test asserts is that the edit stays local and never reaches the
    // older Gateway.
    await expect
      .poll(
        async () => {
          await dragByHandle(
            page,
            dialog.getByRole("button", { name: "Reorder Capability Center" }),
            dialog.getByText("Search", { exact: true }),
          );
          return (await firstMovableRow.textContent()) ?? "";
        },
        { intervals: [1000], timeout: 20_000 },
      )
      .toContain("Capability Center");
    await page.keyboard.press("Escape");
    await expect(customizeDialog(page)).toHaveCount(0);
    await expect(navButtons(page).first()).toContainText("Capability Center");
    // The edit stayed in this browser's shared key and out of the outbox.
    await expect
      .poll(() =>
        page.evaluate(
          (key) =>
            (
              JSON.parse(localStorage.getItem(key) ?? "{}") as {
                navLayout?: { primary?: string[] };
              }
            ).navLayout?.primary?.[0],
          LOCAL_SETTINGS_KEY,
        ),
      )
      .toBe("capabilities");
    expect(patches).toEqual([]);
    // The reload proves the persisted layout, not just the open page's state.
    const reloaded = page.waitForResponse(
      (response) =>
        response.url().endsWith("/api/v1/auth/preferences") &&
        response.request().method() === "GET",
    );
    await page.reload({ waitUntil: "domcontentloaded" });
    await expect(navButtons(page).first()).toContainText("Capability Center");
    // The reloaded page starts auth-disabled again; refresh the AuthProvider
    // so the read below is the real account path, not the local-only one.
    await sidebar(page)
      .getByRole("button", { name: /Settings and more/ })
      .click();
    await page.keyboard.press("Escape");
    await page.evaluate(() =>
      document.dispatchEvent(new Event("visibilitychange")),
    );
    const read = await reloaded;
    expect(read.request().headers()["x-expected-user-id"]).toBe(owner);
    await expect(navButtons(page).first()).toContainText("Capability Center");
    expect(patches).toEqual([]);
  });
});
