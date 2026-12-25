import { type Locator, type Page, expect, test } from "@playwright/test";

import { mockLangGraphAPI } from "./utils/mock-api";

const REPORT_BASENAME =
  "InternationalTechnologyResearchAndIndustryDevelopmentsWeeklyReport";
const DRAFT_NAME = `${REPORT_BASENAME}.html`;
const WEEKLY_REPORT_NAME = `${REPORT_BASENAME}.md`;
const ARTIFACT_PATH = `/artifact-fixtures/${DRAFT_NAME}`;
const THREAD_ID = "00000000-0000-0000-0000-000000003125";
const REPORT_NAME =
  "AI新闻简报_2026-09-24至27日_全球人工智能行业动态与研究进展精选.md";

function writeFileMessages() {
  return [
    {
      type: "human",
      id: "msg-human-artifact",
      content: [{ type: "text", text: "Create a report artifact" }],
    },
    {
      type: "ai",
      id: "msg-ai-write-artifact",
      content: "",
      tool_calls: [
        {
          id: "write-file-artifact",
          name: "write_file",
          args: {
            description: "Writing report artifact",
            path: ARTIFACT_PATH,
            content:
              "<!doctype html><html><body><h1>Report draft</h1></body></html>",
          },
        },
      ],
    },
    {
      type: "tool",
      id: "msg-tool-write-artifact",
      name: "write_file",
      tool_call_id: "write-file-artifact",
      content: "OK",
    },
  ];
}

async function panelWidth(panel: Locator): Promise<number> {
  const box = await panel.boundingBox();
  return box?.width ?? 0;
}

async function dragPanel(handle: Locator, ...deltas: number[]): Promise<void> {
  // hover() waits for a stable bounding box: the open animation moves the
  // 1px-wide divider, so coordinates read any earlier miss it entirely.
  await handle.hover();
  await expect(handle).toHaveAttribute("data-separator", "hover");

  const box = await handle.boundingBox();
  expect(box).not.toBeNull();
  const y = box!.y + box!.height / 2;
  const x = box!.x + box!.width / 2;

  const mouse = handle.page().mouse;
  await mouse.down();
  await expect(handle).toHaveAttribute("data-separator", "active");
  let currentX = x;
  for (const delta of deltas) {
    currentX += delta;
    await mouse.move(currentX, y, { steps: 10 });
  }
  await mouse.up();
}

/** Drag the divider left by `distance` px, widening the right panel. */
async function widenPanel(handle: Locator, distance: number): Promise<void> {
  await dragPanel(handle, -distance);
}

/** Drag the divider right by `distance` px, narrowing the right panel. */
async function narrowPanel(handle: Locator, distance: number): Promise<void> {
  await dragPanel(handle, distance);
}

async function openArtifact(page: Page): Promise<void> {
  await expect(page.getByText(ARTIFACT_PATH)).toBeVisible({ timeout: 15_000 });
  await page.getByText(ARTIFACT_PATH).click();
}

test.describe("Artifacts panel resize", () => {
  test.beforeEach(async ({ page }) => {
    mockLangGraphAPI(page, {
      threads: [
        {
          thread_id: THREAD_ID,
          title: "Artifact panel resize",
          messages: writeFileMessages(),
        },
      ],
    });
    await page.goto(`/workspace/chats/${THREAD_ID}`);
  });

  test("the divider resizes the artifacts panel", async ({ page }) => {
    await openArtifact(page);

    const artifactsPanel = page.locator("#artifacts");
    await expect(artifactsPanel).toBeVisible();

    const handle = page.locator('[data-slot="resizable-handle"]');
    await expect(handle).toBeVisible();
    await handle.hover();

    const widthBefore = await panelWidth(artifactsPanel);
    expect(widthBefore).toBeGreaterThan(0);

    await widenPanel(handle, 200);

    await expect
      .poll(async () => panelWidth(artifactsPanel))
      .toBeGreaterThan(widthBefore + 100);
  });

  test("the full draft filename wraps in a narrow panel", async ({ page }) => {
    // The mobile sheet leaves about 280px for the artifact card at this width.
    await page.setViewportSize({ width: 320, height: 800 });
    await openArtifact(page);
    const panel = page.getByRole("dialog", { name: "Artifacts" });
    const filename = panel.getByText(DRAFT_NAME, { exact: true });
    const lines = await filename.evaluate((element) => {
      const text = document.createRange();
      text.selectNodeContents(element);
      const lineTops = Array.from(text.getClientRects(), (rect) => rect.top);
      return new Set(lineTops).size;
    });
    expect(lines).toBeGreaterThan(1);
    await expectFilenameClearOfControls(panel, filename);
    expect(
      await filename.evaluate((el) => el.scrollHeight - el.clientHeight),
    ).toBeLessThanOrEqual(1);
  });

  test("drag-collapse closes the panel and it can be reopened", async ({
    page,
  }) => {
    await openArtifact(page);

    const artifactsPanel = page.locator("#artifacts");
    const group = page.locator('[data-slot="resizable-panel-group"]');
    const handle = page.locator('[data-slot="resizable-handle"]');
    await expect(artifactsPanel).toBeVisible();

    await narrowPanel(handle, 500);

    await expect(artifactsPanel).toBeHidden();
    await expect(handle).toHaveAttribute("data-separator", "disabled");

    await openArtifact(page);
    await expect(artifactsPanel).toBeVisible();

    const groupWidth = await panelWidth(group);
    await expect
      .poll(async () => panelWidth(artifactsPanel))
      .toBeGreaterThan(groupWidth * 0.19);
  });

  test("reversing a collapse drag before release keeps the panel open", async ({
    page,
  }) => {
    await openArtifact(page);

    const artifactsPanel = page.locator("#artifacts");
    const handle = page.locator('[data-slot="resizable-handle"]');
    await expect(artifactsPanel.getByText(DRAFT_NAME)).toBeVisible();

    // Cross the collapse threshold, then reverse the same drag before the
    // pointer is released. The final non-zero layout should remain open.
    await dragPanel(handle, 500, -500);

    await expect(artifactsPanel).toHaveAttribute("aria-hidden", "false");
    await expect(artifactsPanel.getByText(DRAFT_NAME)).toBeVisible();
    await expect(handle).not.toHaveAttribute("data-separator", "disabled");
  });

  test("a dragged width is kept when the panel is reopened", async ({
    page,
  }) => {
    await openArtifact(page);

    const artifactsPanel = page.locator("#artifacts");
    await expect(artifactsPanel).toBeVisible();

    const handle = page.locator('[data-slot="resizable-handle"]');
    await handle.hover();
    const widthBefore = await panelWidth(artifactsPanel);
    await widenPanel(handle, 200);
    await expect
      .poll(async () => panelWidth(artifactsPanel))
      .toBeGreaterThan(widthBefore + 100);
    const widthAfterDrag = await panelWidth(artifactsPanel);

    await artifactsPanel
      .getByRole("button", { name: /close/i })
      .first()
      .click();
    await expect(artifactsPanel).toBeHidden();

    await openArtifact(page);
    await expect(artifactsPanel).toBeVisible();

    await expect
      .poll(async () => panelWidth(artifactsPanel))
      .toBeGreaterThan(widthAfterDrag - 20);
  });
  test("opening animates the width, dragging does not", async ({ page }) => {
    await expect(page.getByText(ARTIFACT_PATH)).toBeVisible({
      timeout: 15_000,
    });

    // Listen for the transition instead of sampling widths: `transitionrun`
    // fires when the transition is created, so a loaded machine dropping
    // frames cannot turn a real animation into a missed one.
    await page.evaluate(() => {
      const store = window as unknown as { __transitions?: string[] };
      store.__transitions = [];
      document.addEventListener(
        "transitionrun",
        (event) => {
          store.__transitions?.push(event.propertyName);
        },
        true,
      );
    });

    await page.getByText(ARTIFACT_PATH).click();

    await expect
      .poll(async () =>
        page.evaluate(
          () =>
            (window as unknown as { __transitions: string[] }).__transitions,
        ),
      )
      .toContain("flex-grow");

    const artifactsPanel = page.locator("#artifacts");
    const handle = page.locator('[data-slot="resizable-handle"]');
    await expect(artifactsPanel).toBeVisible();
    await handle.hover();

    const transitionDuringDrag = await (async () => {
      const box = await handle.boundingBox();
      const mouse = page.mouse;
      await mouse.down();
      await mouse.move(box!.x - 120, box!.y + box!.height / 2, { steps: 5 });
      const transition = await page.evaluate(() => {
        // `[data-panel]` is the element the library sizes; the child that
        // `className` lands on is not the flex item.
        const panel = document
          .querySelector("#artifacts")
          ?.closest("[data-panel]");
        return panel
          ? window.getComputedStyle(panel).transitionProperty
          : "missing";
      });
      await mouse.up();
      return transition;
    })();

    expect(transitionDuringDrag).not.toContain("flex-grow");
  });
});

async function expectFilenameClearOfControls(
  panel: Locator,
  filename: Locator,
) {
  const controls = panel.getByRole("radio").or(panel.getByRole("button"));
  await expect
    .poll(async () => {
      const title = (await filename.boundingBox())!;
      return controls.evaluateAll(
        (buttons, title) =>
          buttons
            .filter((button) => {
              const box = button.getBoundingClientRect();
              return (
                box.left < title.x + title.width &&
                box.right > title.x &&
                box.top < title.y + title.height &&
                box.bottom > title.y
              );
            })
            .map((button) => button.ariaLabel ?? button.textContent),
        title,
      );
    })
    .toEqual([]);
  await expect(filename).toBeInViewport({ ratio: 1 });
  // A correctly sized trigger can still let its text paint past its own edge.
  await expect
    .poll(() => filename.evaluate((el) => el.scrollWidth - el.clientWidth))
    .toBeLessThanOrEqual(1);
}

async function openSavedReport(page: Page, panel: Locator, filename: string) {
  mockLangGraphAPI(page, {
    threads: [
      {
        thread_id: THREAD_ID,
        title: "AI 新闻简报",
        messages: [
          { type: "human", id: "request", content: "生成一份 AI 新闻简报。" },
          { type: "ai", id: "answer", content: "简报已生成。" },
        ],
        artifacts: [REPORT_NAME, WEEKLY_REPORT_NAME].map(
          (name) => `/mnt/user-data/outputs/${name}`,
        ),
      },
    ],
  });
  await page.route(
    `**/api/threads/${THREAD_ID}/artifacts/mnt/user-data/outputs/*.md`,
    (route) =>
      route.fulfill({ contentType: "text/markdown", body: "# AI 新闻简报" }),
  );
  await page.goto(`/workspace/chats/${THREAD_ID}`);
  await page.getByTestId("artifact-trigger").click();
  await panel
    .getByRole("button", { name: `${filename} Markdown`, exact: true })
    .click();
}

test("the saved file selector shows the full filename on mobile", async ({
  page,
}) => {
  await page.setViewportSize({ width: 320, height: 800 });
  const panel = page.getByRole("dialog", { name: "Artifacts" });
  await openSavedReport(page, panel, WEEKLY_REPORT_NAME);
  const trigger = panel.getByRole("combobox");
  await trigger.press("Enter");

  const menu = page.getByRole("listbox");
  await expect(menu).toBeInViewport({ ratio: 1 });
  const option = menu.getByRole("option", {
    name: WEEKLY_REPORT_NAME,
    exact: true,
  });
  const label = option.getByText(WEEKLY_REPORT_NAME, { exact: true });
  await expect
    .poll(() =>
      label.evaluate((element) => {
        const bounds = element
          .closest('[role="listbox"]')!
          .getBoundingClientRect();
        const text = document.createRange();
        text.selectNodeContents(element);
        const lines = Array.from(text.getClientRects());
        return {
          wrapped: new Set(lines.map((line) => line.top)).size > 1,
          visible: lines.every(
            (line) =>
              line.left >= bounds.left &&
              line.right <= bounds.right &&
              line.top >= bounds.top &&
              line.bottom <= bounds.bottom,
          ),
        };
      }),
    )
    .toEqual({ wrapped: true, visible: true });
  await menu.getByRole("option", { name: REPORT_NAME, exact: true }).click();
  await expect(trigger).toHaveText(REPORT_NAME);
});

for (const resize of ["divider", "browser"] as const) {
  test(`long Markdown filenames stay clear of the controls when resizing the ${resize}`, async ({
    page,
  }) => {
    const wide = { width: 1680, height: 850 };
    await page.setViewportSize(wide);
    const panel = page.locator("#artifacts");
    await openSavedReport(page, panel, REPORT_NAME);
    const heading = panel.getByRole("heading", { name: "AI 新闻简报" });
    await expect(heading).toBeVisible();
    const filename = panel.getByRole("combobox");
    await expect(filename).toHaveText(REPORT_NAME);

    const handle = page.locator('[data-slot="resizable-handle"]');
    await handle.hover();
    const originalWidth = await panelWidth(panel);
    if (resize === "divider") {
      await narrowPanel(handle, 180);
    } else {
      await page.setViewportSize({ ...wide, width: 1000 });
    }
    await expect
      .poll(() => panelWidth(panel))
      .toBeLessThan(originalWidth - 100);
    await expectFilenameClearOfControls(panel, filename);
    await panel.getByRole("radio", { name: "View source" }).click();
    await expect(heading).toBeHidden();
    await panel.getByRole("radio", { name: "Preview" }).click();
    await expect(heading).toBeVisible();

    if (resize === "divider") {
      await widenPanel(handle, 180);
    } else {
      await page.setViewportSize(wide);
    }
    await expect
      .poll(() => panelWidth(panel))
      .toBeGreaterThan(originalWidth - 5);
    await expectFilenameClearOfControls(panel, filename);
    await panel.getByRole("button", { name: "Close", exact: true }).click();
    await expect(panel).toBeHidden();
  });
}
