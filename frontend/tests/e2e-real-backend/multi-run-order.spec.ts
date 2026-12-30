import { expect, test, type Route } from "@playwright/test";

/**
 * Layer 2 (cross-stack contract): reproduces upstream issue #3352 — after the
 * checkpoint no longer holds the older messages (post context-compression), the
 * frontend rebuilds thread history from the per-run endpoints, and the order it
 * rebuilds them in must stay chronological.
 *
 * The dangerous class this guards: a BACKEND change to run ordering silently
 * breaks a FRONTEND assumption. Backend `list_by_thread` returns runs
 * NEWEST-FIRST (PR #2932); the pre-#3354 frontend iterated runs from the end and
 * PREPENDED each loaded page (`core/threads/hooks.ts`), which inverts order. A
 * backend-only ordering test was green the whole time #3352 was live, and the
 * frontend regression unit test hardcodes "backend returns newest-first" in a
 * mock — so only a real frontend against a real backend catches the desync.
 *
 * This drives the REAL frontend against a REAL gateway with two seeded runs and
 * NO checkpoint (the seeder forces the per-run reload path to be the sole source
 * of truth), then asserts the first run's message renders ABOVE the second's.
 * No model, no recording, no API key — the runs are seeded via a test-only
 * endpoint mounted only on the replay gateway.
 */
const APP =
  process.env.E2E_APP_URL ??
  `http://localhost:${process.env.E2E_FRONTEND_PORT ?? "3000"}`;

// Distinctive markers so getByText can't collide with UI chrome.
const ALPHA = "ALPHA-FIRST-QUESTION-7f3a2c";
const OMEGA = "OMEGA-SECOND-QUESTION-9b21d4";

test.describe("multi-run thread renders chronologically (replay, no API key)", () => {
  test("first run renders above second run after history rebuild (#3352)", async ({
    page,
    context,
  }) => {
    const uniq = `${Date.now()}-${Math.floor(Math.random() * 1e6)}`;
    const threadId = `e2e-multi-run-${uniq}`;
    const email = `e2e-${uniq}@example.com`;

    // Register through the frontend origin (same-origin proxy) so the auth
    // cookies are stored for localhost and forwarded to the gateway via the
    // next.config rewrite — never cross-origin from the browser.
    const reg = await context.request.post(`${APP}/api/v1/auth/register`, {
      data: { email, password: "very-strong-password-123" },
    });
    expect(reg.status(), await reg.text()).toBe(201);

    const cookies = await context.cookies();
    const csrf = cookies.find((c) => c.name === "csrf_token")?.value;
    expect(csrf, "register must set csrf_token cookie").toBeTruthy();

    // Seed two runs in one thread: run-1 (ALPHA) older, run-2 (OMEGA) newer, so
    // the real backend's list_by_thread returns them newest-first. No checkpoint
    // is seeded — that is the #3352 precondition.
    const seed = await context.request.post(`${APP}/api/test-only/seed-runs`, {
      headers: { "X-CSRF-Token": csrf! },
      data: {
        thread_id: threadId,
        runs: [
          {
            run_id: `${threadId}-r1`,
            created_at: "2026-01-01T00:00:00+00:00",
            messages: [
              { role: "human", content: ALPHA, id: `${threadId}-a-h` },
              { role: "ai", content: "ALPHA reply", id: `${threadId}-a-a` },
            ],
          },
          {
            run_id: `${threadId}-r2`,
            created_at: "2026-01-01T00:01:00+00:00",
            messages: [
              { role: "human", content: OMEGA, id: `${threadId}-o-h` },
              { role: "ai", content: "OMEGA reply", id: `${threadId}-o-a` },
            ],
          },
        ],
      },
    });
    expect(seed.status(), await seed.text()).toBe(200);

    // Load the thread fresh — triggers useThreadHistory's per-run reload path.
    await page.goto(`/workspace/chats/${threadId}`);

    const alpha = page.getByText(ALPHA, { exact: false });
    const omega = page.getByText(OMEGA, { exact: false });
    await expect(alpha).toBeVisible({ timeout: 60_000 });
    await expect(omega).toBeVisible({ timeout: 30_000 });
    // Each marker renders exactly once (guards against accidental duplicate matches).
    expect(await alpha.count(), "ALPHA should render exactly once").toBe(1);
    expect(await omega.count(), "OMEGA should render exactly once").toBe(1);

    // The contract: ALPHA (first run) must render ABOVE OMEGA (second run). With
    // the #3352 bug the per-run rebuild inverts this and OMEGA renders first.
    const alphaBox = await alpha.first().boundingBox();
    const omegaBox = await omega.first().boundingBox();
    expect(alphaBox, "ALPHA must have a layout box").toBeTruthy();
    expect(omegaBox, "OMEGA must have a layout box").toBeTruthy();
    expect(
      alphaBox!.y,
      `chronological order broken: ALPHA(first run) rendered at y=${alphaBox!.y}, OMEGA(second run) at y=${omegaBox!.y} — backend list_by_thread ordering and frontend history rebuild are out of sync (#3352)`,
    ).toBeLessThan(omegaBox!.y);
  });
});

test("replays reused call IDs before and after loading the earlier dispatch", async ({
  page,
  request,
}, testInfo) => {
  const threadId = `replay-tasks-${Date.now()}`;
  const runId = `${threadId}-run`;
  const task = (id: string, description: string, steps: string[]) => ({
    role: "task",
    id,
    task_id: "call_0",
    description,
    steps,
  });
  const earlier = task("dispatch-1", "Inspect sources", [
    "read_file",
    "list_dir",
  ]);
  const later = task("dispatch-2", "Write report", ["write_file"]);
  const seed = await request.post("/api/test-only/seed-runs", {
    data: {
      thread_id: threadId,
      runs: [
        {
          run_id: runId,
          created_at: new Date().toISOString(),
          messages: [
            { role: "human", id: "start", content: "Prepare a report" },
            earlier,
            ...Array.from({ length: 53 }, (_, i) => ({
              role: "ai",
              id: `note-${i}`,
              content: `Checked source ${i + 1}.`,
            })),
            later,
            { role: "ai", id: "answer", content: "Report ready" },
          ],
        },
      ],
    },
  });
  expect(seed.ok(), await seed.text()).toBeTruthy();

  // Hold just the older page. Both the messages and the steps come from the Gateway.
  let olderPage: Route | undefined;
  await page.route("**/messages/page*before_seq=*", (route) => {
    olderPage = route;
  });
  const reads: (string | null)[] = [];
  page.on("request", (req) => {
    const url = new URL(req.url());
    if (
      url.pathname.endsWith(`/runs/${runId}/events`) &&
      url.searchParams.get("task_id") === "call_0"
    )
      reads.push(url.searchParams.get("dispatch_message_id"));
  });
  const log = page.getByRole("log");
  const button = (name: string) =>
    log.getByRole("button", { name: new RegExp(name) });
  try {
    await page.goto(`/workspace/chats/${threadId}`);
    await button(later.description).click();
    await expect(log.getByText("write_file", { exact: true })).toBeVisible();
    await expect(button(earlier.description)).toHaveCount(0);
    await expect(log.getByText("list_dir", { exact: true })).toHaveCount(0);
    expect(reads).toEqual([later.id]);
    await page.screenshot({
      path: testInfo.outputPath("later-dispatch.png"),
      animations: "disabled",
    });
    await log.evaluate((el) => el.scrollTo({ top: 0 }));
    await expect.poll(() => !!olderPage).toBe(true);
    await olderPage!.continue();
    olderPage = undefined;
    await button(earlier.description).click();
    await expect(log).toContainText(
      /Inspect sources.*read_file.*list_dir.*Write report.*write_file/s,
    );
    expect(reads).toEqual([later.id, earlier.id]);
  } finally {
    await olderPage?.abort();
  }
});

test("a direct message link supports paging, reload and return to latest history", async ({
  page,
  request,
}) => {
  const threadId = `history-${Date.now()}`;
  const created = await request.post("/api/threads", {
    data: { thread_id: threadId },
  });
  expect(created.ok(), await created.text()).toBeTruthy();

  const needle = "Historical report";
  const messages = Array.from({ length: 140 }, (_, i) => ({
    id: `${threadId}-message-${i}`,
    role: i % 2 ? "ai" : "human",
    content: i === 5 ? needle : `History entry ${i}`,
  }));
  const seeded = await request.post("/api/test-only/seed-runs", {
    data: {
      thread_id: threadId,
      runs: [
        {
          run_id: `${threadId}-run`,
          created_at: "2026-10-25T08:00:00Z",
          messages,
        },
      ],
    },
  });
  expect(seeded.ok(), await seeded.text()).toBeTruthy();
  await page.goto(
    `/workspace/chats/${threadId}?message=${threadId}-message-5&message_seq=6`,
  );
  const window = page.getByTestId("search-message-window");
  const target = window.locator('[data-search-target="true"]');
  await expect(target).toContainText(needle);
  await expect(target).toBeInViewport();
  await expect(window.locator("article")).toHaveCount(26);
  await window.getByRole("button", { name: "Later messages" }).click();
  await expect(target).toHaveAttribute(
    "data-message-id",
    `${threadId}-message-25`,
  );
  await window.getByRole("button", { name: "Earlier messages" }).click();
  await expect(target).toHaveAttribute(
    "data-message-id",
    `${threadId}-message-5`,
  );
  await page.reload();
  await expect(target).toContainText(needle);
  await window
    .getByRole("button", { name: "Return to latest messages" })
    .click();
  await expect(page).not.toHaveURL(/[?&]message(_seq)?=/);
  await expect(window).toBeHidden();
  await expect(
    page.getByText("History entry 139", {
      exact: true,
    }),
  ).toBeVisible();
});
