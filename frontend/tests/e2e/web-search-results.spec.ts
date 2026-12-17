import { expect, test, type Locator, type Page } from "@playwright/test";

import { mockLangGraphAPI } from "./utils/mock-api";

const THREAD_ID = "00000000-0000-0000-0000-000000005880";
const QUERY = "renewable energy";
const STEP_LABEL = `Search on the web for "${QUERY}"`;
const SOURCE_TITLE = "Renewable energy news";
const SOURCE_URL = "https://example.com/news";

for (const shape of [
  "array",
  "webz",
  "webz-malformed",
  "deepseek-citations",
  "dual-fields",
] as const) {
  test(`search source details from ${shape} results survive reload`, async ({
    page,
  }) => {
    const results: unknown[] = [
      {
        title: SOURCE_TITLE,
        url: SOURCE_URL,
        content: "CONTENT_ONLY",
        published_at: "2026-09-20T12:00:00Z",
        source: { domain: "example.com", language: "english", country: "US" },
      },
    ];
    let expectedSummary = "CONTENT_ONLY";
    if (shape === "webz-malformed") {
      results.unshift(null, {
        title: { text: "Invalid title" },
        url: "https://example.com/invalid",
      });
      results.push({ title: "Invalid URL", url: 42 });
    }
    if (shape === "deepseek-citations") {
      expectedSummary = "SNIPPET_ONLY";
      results[0] = {
        source_id: 1,
        title: SOURCE_TITLE,
        url: SOURCE_URL,
        snippet: "SNIPPET_ONLY",
      };
    }
    if (shape === "dual-fields") {
      expectedSummary = "SNIPPET_ONLY";
      results[0] = {
        title: SOURCE_TITLE,
        url: SOURCE_URL,
        snippet: "SNIPPET_ONLY",
        content: "CONTENT_ONLY",
      };
    }
    const payload =
      shape === "array"
        ? results
        : shape === "deepseek-citations"
          ? {
              query: QUERY,
              total_results: results.length,
              results,
              answer: "ANSWER_ONLY",
              citations: [{ excerpt: "CITATION_ONLY", source_ids: [1] }],
              truncated: false,
            }
          : {
              query: QUERY,
              returned_results: results.length,
              results,
            };
    mockSearchThread(page, payload);
    await page.goto(`/workspace/chats/${THREAD_ID}`);

    const step = searchStep(page);
    const { list, row, link } = sourceRow(step, SOURCE_TITLE);
    const urlText = row.locator("bdi");
    const assertDetails = async () => {
      await expect(list).toBeVisible();
      await expect(row).toHaveCount(1);
      await expect(link).toBeVisible();
      await expect(link).toHaveAttribute("href", SOURCE_URL);
      await expect(link).toHaveAttribute("rel", "noopener noreferrer");
      await expect(link).toHaveCSS("text-decoration-line", "underline");
      await expect(list.getByRole("link")).toHaveCount(1);
      await expect(urlText).toHaveText(SOURCE_URL);
      await expect(
        row.getByText(expectedSummary, { exact: true }),
      ).toBeVisible();
      if (shape === "dual-fields") {
        await expect(
          row.getByText("SNIPPET_ONLY", { exact: true }),
        ).toHaveCount(1);
        await expect(
          step.getByText("CONTENT_ONLY", { exact: true }),
        ).toHaveCount(0);
      }
      if (shape === "deepseek-citations") {
        await expect(
          step.getByText("ANSWER_ONLY", { exact: true }),
        ).toHaveCount(0);
        await expect(
          step.getByText("CITATION_ONLY", { exact: true }),
        ).toHaveCount(0);
      }
      await expect(
        step.getByText("Invalid title", { exact: true }),
      ).toHaveCount(0);
    };

    await assertDetails();
    await page.reload();
    await assertDetails();
  });
}

test("unsafe search sources keep text details without adding a link", async ({
  page,
}) => {
  mockSearchThread(page, [
    {
      title: "Unsafe source",
      url: "javascript:alert(1)",
      content: "CONTENT_ONLY",
    },
  ]);
  await page.goto(`/workspace/chats/${THREAD_ID}`);

  const step = searchStep(page);
  const list = step.getByRole("list");
  const unsafe = list.locator('[aria-label="Unsafe link omitted"]');
  const row = list.getByRole("listitem").filter({ hasText: "Unsafe source" });
  await expect(unsafe).toHaveText("Unsafe source");
  await expect(row.getByRole("link")).toHaveCount(0);
  await expect(row.locator("bdi")).toHaveText("javascript:alert(1)");
  await expect(row.getByText("CONTENT_ONLY", { exact: true })).toBeVisible();
});

test("long source details wrap and summaries clamp at 375px", async ({
  page,
}, testInfo) => {
  await page.setViewportSize({ width: 375, height: 900 });
  const longToken = `TITLE_${"x".repeat(180)}`;
  const longUrl = `https://example.com/${"segment".repeat(60)}`;
  const longSummary = `SUMMARY_${"withoutspaces".repeat(60)}`;
  const cjkSummary = "中文摘要".repeat(100);
  mockSearchThread(page, [
    { title: longToken, url: longUrl, snippet: longSummary },
    {
      title: "CJK source",
      url: "https://example.com/cjk",
      content: cjkSummary,
    },
  ]);
  await page.goto(`/workspace/chats/${THREAD_ID}`);

  const step = searchStep(page);
  await expect(step.getByRole("list")).toBeVisible();
  const documentWidth = await page.evaluate(() => ({
    client: document.documentElement.clientWidth,
    scroll: document.documentElement.scrollWidth,
  }));
  expect(documentWidth.scroll).toBeLessThanOrEqual(documentWidth.client + 1);

  for (const source of [
    { title: longToken, url: longUrl, summary: longSummary },
    {
      title: "CJK source",
      url: "https://example.com/cjk",
      summary: cjkSummary,
    },
  ]) {
    const { row, link } = sourceRow(step, source.title);
    const urlText = row.locator("bdi");
    const summary = row.getByText(source.summary, { exact: true });
    await expect(row).toBeVisible();
    await expect(link).toHaveText(source.title);
    await expect(urlText).toHaveText(source.url);
    await expect(summary).toBeVisible();
    await expect(summary).toHaveText(source.summary);
    await expectWrapped(link);
    await expectWrapped(urlText);
    await expectWrapped(summary);

    const summaryMetrics = await summary.evaluate((element) => {
      const style = getComputedStyle(element);
      return {
        clientHeight: element.clientHeight,
        scrollHeight: element.scrollHeight,
        lineHeight: Number.parseFloat(style.lineHeight),
        verticalPadding:
          Number.parseFloat(style.paddingTop) +
          Number.parseFloat(style.paddingBottom),
      };
    });
    expect(Number.isFinite(summaryMetrics.lineHeight)).toBe(true);
    expect(
      summaryMetrics.clientHeight - summaryMetrics.verticalPadding,
    ).toBeLessThanOrEqual(3 * summaryMetrics.lineHeight + 1);
    expect(summaryMetrics.scrollHeight).toBeGreaterThan(
      summaryMetrics.clientHeight,
    );

    const urlRight = await urlText.evaluate(
      (element) => element.getBoundingClientRect().right,
    );
    const rowMetrics = await row.evaluate((element) => ({
      right: element.getBoundingClientRect().right,
      clientWidth: element.clientWidth,
      scrollWidth: element.scrollWidth,
    }));
    expect(rowMetrics.clientWidth).toBeGreaterThan(0);
    expect(rowMetrics.scrollWidth).toBeLessThanOrEqual(
      rowMetrics.clientWidth + 1,
    );
    expect(urlRight).toBeLessThanOrEqual(rowMetrics.right + 1);
    expect(urlRight).toBeLessThanOrEqual(documentWidth.client + 1);
  }

  const screenshot = testInfo.outputPath("web-search-trace-375.png");
  await page.screenshot({ path: screenshot, fullPage: true });
  await testInfo.attach("web-search-trace-375", {
    path: screenshot,
    contentType: "image/png",
  });
});

function searchStep(page: Page) {
  const label = page.getByText(STEP_LABEL, { exact: true });
  return label.locator("..");
}

function sourceRow(step: Locator, title: string) {
  const list = step.getByRole("list");
  const link = list.getByRole("link", { name: title, exact: true });
  const row = list.getByRole("listitem").filter({ hasText: title });
  return { list, row, link };
}

async function expectWrapped(element: Locator) {
  const metrics = await element.evaluate((node) => ({
    display: getComputedStyle(node).display,
    clientWidth: node.clientWidth,
    scrollWidth: node.scrollWidth,
  }));
  expect(metrics.display).not.toBe("inline");
  expect(metrics.clientWidth).toBeGreaterThan(0);
  expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.clientWidth + 1);
}

function mockSearchThread(page: Page, payload: unknown) {
  mockLangGraphAPI(page, {
    threads: [
      {
        thread_id: THREAD_ID,
        title: "News research",
        messages: [
          { type: "human", id: "human", content: "Find recent energy news" },
          {
            type: "ai",
            id: "ai-search",
            content: "",
            tool_calls: [
              {
                id: "search-5880",
                name: "web_search",
                args: { query: QUERY },
              },
            ],
          },
          {
            type: "tool",
            id: "search-result",
            tool_call_id: "search-5880",
            name: "web_search",
            content: JSON.stringify(payload),
          },
          {
            type: "ai",
            id: "answer",
            content: "The news search is complete.",
          },
        ],
      },
    ],
  });
}
