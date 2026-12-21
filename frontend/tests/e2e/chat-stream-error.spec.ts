import { expect, test } from "@playwright/test";

import {
  mockLangGraphAPI,
  MOCK_RUN_ID,
  MOCK_THREAD_ID,
} from "./utils/mock-api";

for (const { status, body, message } of [
  {
    status: 502,
    body: '{"detail":"upstream failed"}',
    message:
      "The service is temporarily unavailable (HTTP 502). Please try again.",
  },
  {
    status: 409,
    body: '{"detail":"Another run is active"}',
    message: 'HTTP 409: {"detail":"Another run is active"}',
  },
]) {
  test(`shows the expected chat error for HTTP ${status}`, async ({ page }) => {
    const streamWarnings: string[] = [];
    page.on("console", (entry) => {
      if (
        entry.type() === "warning" &&
        entry.text().startsWith("Chat stream request failed:")
      ) {
        streamWarnings.push(entry.text());
      }
    });

    mockLangGraphAPI(page);
    await page.route(
      /\/api\/langgraph\/(?:threads\/[^/]+\/)?runs\/stream$/,
      (route) =>
        route.fulfill({ status, contentType: "application/json", body }),
    );

    await page.goto("/workspace/chats/new");
    const composer = page.getByRole("textbox", {
      name: /how can i assist you/i,
    });
    await composer.fill("Send a message");
    await composer.press("Enter");

    await expect(page.locator("[data-sonner-toast]").last()).toHaveText(
      message,
    );
    expect(streamWarnings).toEqual(
      status === 502 ? [`Chat stream request failed: HTTP 502: ${body}`] : [],
    );
  });
}

test("shows the answer of a run that ends after rejoining it failed", async ({
  page,
}) => {
  const runId = "00000000-0000-0000-0000-0000000000a1";
  const question = { type: "human", id: "human-1", content: "Sum the totals" };
  const answer = { type: "ai", id: "ai-1", content: "The totals add up." };
  let joins = 0;
  let releaseFirstJoin!: () => void;
  const firstJoinPending = new Promise<void>((resolve) => {
    releaseFirstJoin = resolve;
  });
  let historyReads = 0;
  let historyReadsAtLastJoin = Infinity;
  let finished = false;
  const status = () => (finished ? "success" : "running");
  const run = () => ({
    run_id: runId,
    thread_id: MOCK_THREAD_ID,
    assistant_id: "lead_agent",
    status: status(),
    metadata: {},
    kwargs: {},
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  });
  mockLangGraphAPI(page, {
    threads: [
      { thread_id: MOCK_THREAD_ID, title: "Totals", messages: [question] },
    ],
  });
  await page.route("**/api/features", (route) =>
    route.fulfill({ json: { run_inputs: true } }),
  );
  await page.route(`**/api/threads/${MOCK_THREAD_ID}/inputs`, (route) =>
    route.fulfill({
      json: { items: [], active_run_id: finished ? null : runId },
    }),
  );
  await page.route(
    new RegExp(`/api/langgraph/threads/${MOCK_THREAD_ID}/runs(?:\\?|$)`),
    (route) => route.fulfill({ json: [run()] }),
  );
  await page.route(
    new RegExp(
      `/api/langgraph/threads/${MOCK_THREAD_ID}/runs/${runId}(?:\\?|$)`,
    ),
    (route) => route.fulfill({ json: run() }),
  );
  // Every rejoin loses its connection. Hold the first attempt open so the
  // browser can assert the running state before the connection fails.
  await page.route(
    new RegExp(`/api/langgraph/threads/${MOCK_THREAD_ID}/runs/${runId}/stream`),
    async (route) => {
      const attempt = ++joins;
      if (attempt === 1) await firstJoinPending;
      if (attempt === 3) historyReadsAtLastJoin = historyReads;
      return route.abort("connectionrefused");
    },
  );
  await page.route(
    new RegExp(`/api/threads/${MOCK_THREAD_ID}/messages/page`),
    (route) => {
      historyReads += 1;
      return route.fulfill({
        json: {
          data: (finished ? [question, answer] : [question]).map(
            (message, index) => ({
              run_id: runId,
              seq: index + 1,
              content: message,
              metadata: { caller: "lead_agent" },
              created_at: `2026-01-01T00:00:0${index}Z`,
            }),
          ),
          has_more: false,
          next_before_seq: null,
        },
      });
    },
  );

  try {
    await page.goto(`/workspace/chats/${MOCK_THREAD_ID}`);
    await expect(
      page.getByRole("button", { name: "Stop current task" }),
    ).toBeVisible();
  } finally {
    releaseFirstJoin();
  }
  await expect.poll(() => joins, { timeout: 15_000 }).toBe(3);
  // The last failure has reloaded history. Only then does the run end, so no
  // reload that the failure itself triggers can pick up the answer.
  await expect.poll(() => historyReads > historyReadsAtLastJoin).toBe(true);
  finished = true;

  // No stream reports this end, so the chat must notice it on its own.
  await expect(page.getByText(answer.content)).toBeVisible({ timeout: 10_000 });
  await expect(
    page.getByRole("button", { name: "Stop current task" }),
  ).toHaveCount(0);
  expect(joins).toBe(3);
});

test("keeps the submitted question through an SSE replay gap", async ({
  page,
}) => {
  const title = "Budget review";
  const history = [
    {
      type: "human",
      id: "first-question",
      content: "What did we spend last week?",
    },
    { type: "ai", id: "first-answer", content: "Last week’s total was $120." },
  ];
  const question = "What did we spend this week?";
  const reply = {
    type: "ai",
    id: "budget-answer",
    content: "This week’s total was $96.",
  };
  const finalReply = {
    ...reply,
    content: "We spent $96 this week, including shipping.",
  };
  const mock = mockLangGraphAPI(page, {
    threads: [{ thread_id: MOCK_THREAD_ID, title, messages: history }],
  });
  await page.route("**/api/threads/*/coordination-tasks?**", (route) =>
    route.fulfill({ json: { tasks: [], total: 0, limit: 100, offset: 0 } }),
  );
  const thread = `**/api/langgraph/threads/${MOCK_THREAD_ID}`;
  const frame = (event: string, data: unknown) =>
    `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
  let submitted: { type: "human"; id: string; content: string };
  let posts = 0;
  let stateReads = 0;
  const cursors: (string | undefined)[] = [];
  let deliverGap!: () => void;
  let deliverEcho!: () => void;
  const beforeGap = new Promise<void>((resolve) => {
    deliverGap = resolve;
  });
  const beforeEcho = new Promise<void>((resolve) => {
    deliverEcho = resolve;
  });
  let deliveredEcho = false;

  await page.route(`${thread}/runs/stream`, async (route) => {
    submitted = route.request().postDataJSON().input.messages.at(-1);
    posts++;
    await beforeGap;
    return route.fulfill({
      contentType: "text/event-stream",
      headers: {
        "Content-Location": `/threads/${MOCK_THREAD_ID}/runs/${MOCK_RUN_ID}`,
      },
      body:
        frame("metadata", { run_id: MOCK_RUN_ID, thread_id: MOCK_THREAD_ID }) +
        frame("gap", {
          code: "stream_replay_gap",
          run_id: MOCK_RUN_ID,
          requested_event_id: null,
          earliest_available_event_id: "2-0",
          latest_available_event_id: "3-0",
          recovery: "reload_durable_state",
        }),
    });
  });

  await page.route(`${thread}/state*`, (route) => {
    if (!submitted || deliveredEcho) return route.fallback();
    stateReads++;
    const hidden = {
      type: "system",
      id: submitted.id,
      content: "Hidden context",
      additional_kwargs: { hide_from_ui: true },
    };
    return route.fulfill({
      json: {
        values: { messages: [...history, hidden, reply] },
      },
    });
  });

  await page.route(`${thread}/runs/${MOCK_RUN_ID}/stream*`, async (route) => {
    cursors.push(route.request().headers()["last-event-id"]);
    await beforeEcho;
    const echoed = { ...submitted, id: submitted.id + "__user" };
    deliveredEcho = true;
    mock.upsertThread({
      thread_id: MOCK_THREAD_ID,
      title,
      messages: [...history, echoed, finalReply],
    });
    return route.fulfill({
      contentType: "text/event-stream",
      body:
        frame("messages", [echoed, {}]) +
        frame("messages", [finalReply, {}]) +
        frame("end", {}),
    });
  });

  const log = page.getByRole("log");
  const turn = async (answer: string) => {
    const text = await log.innerText();
    return {
      questions: text.split(question).length - 1,
      answerFollows:
        text.includes(question) &&
        text.indexOf(answer) > text.indexOf(question),
    };
  };
  try {
    await page.goto(`/workspace/chats/${MOCK_THREAD_ID}`);
    await expect(log.getByText(history[1]!.content)).toBeVisible();
    const composer = page.getByRole("textbox", {
      name: /how can i assist you/i,
    });
    await composer.fill(question);
    await composer.press("Enter");
    await expect(log.getByText(question, { exact: true })).toBeVisible();
    deliverGap();

    await expect.poll(() => cursors).toEqual(["3-0"]);
    await expect(log.getByText(reply.content, { exact: true })).toBeVisible();
    await expect
      .poll(() => turn(reply.content))
      .toEqual({ questions: 1, answerFollows: true });
    expect(stateReads).toBe(1);

    deliverEcho();
    await expect
      .poll(() => turn(finalReply.content))
      .toEqual({ questions: 1, answerFollows: true });
    expect(posts).toBe(1);
    expect(cursors).toEqual(["3-0"]);
  } finally {
    deliverGap();
    deliverEcho();
  }
});
