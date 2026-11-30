import { expect, test } from "@playwright/test";

import { MOCK_THREAD_ID, mockLangGraphAPI } from "./utils/mock-api";

const sourceId = "0123456789abcdef0123456789abcdef-1";
const messages = [
  { id: "human-1", type: "human", content: "What is the maximum pressure?" },
  {
    id: "ai-search",
    type: "ai",
    content: "",
    tool_calls: [
      {
        id: "search-1",
        name: "knowledge_search",
        args: { query: "maximum pressure" },
      },
    ],
  },
  {
    id: "tool-1",
    type: "tool",
    name: "knowledge_search",
    tool_call_id: "search-1",
    content: `[citation:1](#knowledge-${sourceId}) Engineering / Safety manual.pdf\nMaximum pressure: 42 kPa.`,
    artifact: {
      knowledge_sources: {
        version: 1,
        sources: [
          {
            id: sourceId,
            provider: "ragflow",
            dataset_name: "Engineering",
            document_name: "Safety manual.pdf",
            dataset_id: "dataset-a",
            document_id: "doc-a",
            chunk_id: "chunk-a",
            text: "Maximum pressure: 42 kPa.\nInspect the seal before operation.",
            pages: [3],
            truncated: false,
          },
        ],
      },
    },
  },
  {
    id: "answer-1",
    type: "ai",
    content: `The maximum pressure is **42 kPa**. [citation:1](#knowledge-${sourceId})\n\n## Sources\n- [Safety manual.pdf](#knowledge-${sourceId})`,
  },
];

test("knowledge references open source evidence before and after history reload", async ({
  page,
}, testInfo) => {
  mockLangGraphAPI(page, {
    threads: [
      {
        thread_id: MOCK_THREAD_ID,
        title: "Knowledge source verification",
        messages,
      },
    ],
  });
  await page.goto(`/workspace/chats/${MOCK_THREAD_ID}`);
  const source = page.getByRole("button", {
    name: "View source: Safety manual.pdf",
  });
  await expect(source.first()).toBeVisible();
  await source.first().click();
  await expect(page.getByRole("dialog")).toContainText(
    "Maximum pressure: 42 kPa.",
  );
  await expect(page.getByRole("dialog")).toContainText("Pages 3");
  await expect(page.getByRole("dialog")).toHaveCSS("opacity", "1");
  await page.screenshot({
    path: testInfo.outputPath("knowledge-citation-desktop.png"),
    fullPage: true,
  });
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Close", exact: true })
    .click();
  // Sources-section links have an ordinary title, without the citation prefix.
  const titledSource = source.filter({ hasText: "Safety manual.pdf" }).first();
  await titledSource.click();
  await expect(page.getByRole("dialog")).toContainText(
    "Maximum pressure: 42 kPa.",
  );
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Close", exact: true })
    .click();
  await page.reload();
  await expect(source.first()).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  await titledSource.click();
  await expect(page.getByRole("dialog")).toContainText(
    "Inspect the seal before operation.",
  );
  await expect(page.getByRole("dialog")).toHaveCSS("opacity", "1");
  await page.screenshot({
    path: testInfo.outputPath("knowledge-citation-mobile.png"),
    fullPage: true,
  });
});

test("shared citations resolve only preceding evidence when scrolling loads older history", async ({
  page,
}, testInfo) => {
  const earlier = {
    id: "a".repeat(32),
    provider: "lightrag",
    title: "Earlier policy",
    excerpt: "Inspect the pressure seal before starting.",
  };
  const later = {
    id: "b".repeat(32),
    provider: "lightrag",
    title: "Later policy",
    excerpt: "Document the release after shutdown.",
  };
  const reference = (source: typeof earlier) =>
    `[citation:${source.title}](#knowledge-source-${source.id})`;
  const search = (source: typeof earlier) => [
    {
      id: `search-${source.id}`,
      type: "ai",
      content: "",
      tool_calls: [
        {
          id: `call-${source.id}`,
          name: "knowledge_search",
          args: { query: source.title },
        },
      ],
    },
    {
      id: `tool-${source.id}`,
      type: "tool",
      name: "knowledge_search",
      tool_call_id: `call-${source.id}`,
      content: `${reference(source)}\n${source.excerpt}`,
      artifact: {
        knowledge_sources_version: 1,
        knowledge_sources: [source],
      },
    },
  ];
  const history = [
    {
      id: "older-question",
      type: "human",
      content: "Retrieve the startup policy.",
    },
    ...search(earlier),
    // Keep the history sentinel offscreen until the user scrolls up.
    {
      id: "current-question",
      type: "human",
      content: "Review the maintenance procedure. ".repeat(260),
    },
    {
      id: "shared-answer",
      type: "ai",
      content: `Check both policies. ${reference(earlier)} ${reference(later)}`,
    },
    {
      id: "later-question",
      type: "human",
      content: "Retrieve the shutdown policy.",
    },
    ...search(later),
  ].map((content, index) => ({
    content,
    seq: index + 1,
    run_id: "knowledge-pagination-run",
    metadata: { caller: "lead_agent" },
    created_at: "2025-06-03T12:00:00Z",
  }));
  const firstLoadedSeq = 4;
  const historyRoute = `**/api/threads/${MOCK_THREAD_ID}/messages/page**`;
  const latestRows = history.filter(({ seq }) => seq >= firstLoadedSeq);
  const olderRows = history.filter(({ seq }) => seq < firstLoadedSeq);
  let releaseLatestPage!: () => void;
  const latestPage = new Promise<void>((resolve) => {
    releaseLatestPage = resolve;
  });
  let olderRequests = 0;
  mockLangGraphAPI(page, {
    threads: [
      {
        thread_id: MOCK_THREAD_ID,
        title: "Shared knowledge history",
        messages: latestRows.map(({ content }) => content),
      },
    ],
  });
  await page.route(historyRoute, async (route) => {
    const cursor = new URL(route.request().url()).searchParams.get(
      "before_seq",
    );
    const isLatest = cursor === null;
    if (isLatest) {
      // Keep the checkpoint visible while the conversation settles at the
      // bottom. Once the feed advertises a cursor, only scrolling exposes it.
      await latestPage;
    } else {
      expect(cursor).toBe(String(firstLoadedSeq));
      olderRequests += 1;
    }
    return route.fulfill({
      json: {
        data: isLatest ? latestRows : olderRows,
        has_more: isLatest,
        next_before_seq: isLatest ? firstLoadedSeq : null,
      },
    });
  });

  await page.goto(`/workspace/chats/${MOCK_THREAD_ID}`);
  const conversation = page.getByRole("log");
  const turn = conversation
    .locator("[data-assistant-turn]")
    .filter({ hasText: "Check both policies." });
  const answer = turn.locator("p").filter({ hasText: "Check both policies." });
  const earlierButton = answer.getByRole("button", {
    name: earlier.title,
    exact: true,
  });
  const laterButton = answer.getByRole("button", {
    name: later.title,
    exact: true,
  });
  const panel = turn.getByText("Used 1 source", { exact: true });
  const centerTurn = () =>
    turn.evaluate((el) => el.scrollIntoView({ block: "center" }));
  const scroller = conversation.locator(":scope > div").first();
  await expect(answer).toBeInViewport();
  await expect
    .poll(() => scroller.evaluate((el) => el.scrollTop))
    .toBeGreaterThan(250);
  releaseLatestPage();
  await expect(
    conversation.getByRole("button", { name: "Load more" }),
  ).toBeAttached();
  await expect(
    answer.getByText(`citation:${earlier.title}`, { exact: true }),
  ).toBeVisible();
  await expect(
    answer.getByText(`citation:${later.title}`, { exact: true }),
  ).toBeVisible();
  await expect(earlierButton).toHaveCount(0);
  await expect(laterButton).toHaveCount(0);
  await expect(turn.getByText(/^Used \d+ sources?$/)).toHaveCount(0);
  expect(olderRequests).toBe(0);
  await centerTurn();
  await expect(answer).toBeInViewport();
  await page.screenshot({
    path: testInfo.outputPath("shared-citations-BEFORE.png"),
  });

  const olderPage = page.waitForResponse((response) => {
    const url = new URL(response.url());
    return (
      url.pathname.endsWith("/messages/page") &&
      url.searchParams.get("before_seq") === String(firstLoadedSeq) &&
      response.ok()
    );
  });
  await scroller.hover();
  await page.mouse.wheel(0, -10_000);
  await olderPage;
  await answer.scrollIntoViewIfNeeded();

  // The panel can pick up newly loaded evidence even if the memoized Markdown
  // renderer is still using the scope from before pagination.
  await expect(panel).toBeVisible();
  await panel.click();
  const entry = turn.getByText(`1. ${earlier.title} · lightrag · 1 cite`, {
    exact: true,
  });
  await entry.click();
  const panelExcerpt = entry.locator("..").locator("blockquote");
  await expect(panelExcerpt).toHaveText(earlier.excerpt);
  await expect(earlierButton).toBeVisible();
  await expect(laterButton).toHaveCount(0);
  await expect(
    answer.getByText(`citation:${later.title}`, { exact: true }),
  ).toBeVisible();
  await expect(turn.getByText(/Later policy · lightrag/)).toHaveCount(0);
  await centerTurn();
  await expect(panelExcerpt).toBeInViewport();
  await earlierButton.click();
  const inlineCard = page.locator("[data-slot='hover-card-content']");
  const inlineExcerpt = inlineCard.locator("blockquote");
  await expect(inlineExcerpt).toHaveText(await panelExcerpt.innerText());
  await expect(inlineCard).toHaveCSS("opacity", "1");
  await page.screenshot({
    path: testInfo.outputPath("shared-citations-AFTER.png"),
  });
});
