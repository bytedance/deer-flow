import {
  expect,
  test,
  type Locator,
  type Page,
  type Route,
} from "@playwright/test";

import { buildComposerDraftKey } from "../../src/core/threads/composer-draft";

import {
  handleRunStream,
  MOCK_THREAD_ID,
  mockLangGraphAPI,
  runStreamThreadId,
  visibleRunInputMessages,
} from "./utils/mock-api";

const RESEARCH_PROMPT =
  "Conduct a deep dive research on [topic], and summarize the findings.";
const UNFINISHED_TEMPLATE_MESSAGE =
  "Replace the suggestion placeholder before sending.";

const isMac = process.platform === "darwin";
const editingShortcuts = {
  start: isMac ? "Meta+ArrowUp" : "Control+Home",
  end: isMac ? "Meta+ArrowDown" : "Control+End",
  undo: "ControlOrMeta+z",
  redo: isMac ? "Meta+Shift+z" : "Control+y",
};

function pressEditingShortcut(
  input: Locator,
  action: keyof typeof editingShortcuts,
) {
  return input.press(editingShortcuts[action]);
}

async function chooseResearchPrompt(page: Page) {
  const textarea = page.getByPlaceholder(/how can i assist you/i);
  await page.getByRole("button", { name: "Research", exact: true }).click();
  await expect(textarea).toHaveValue(RESEARCH_PROMPT);
  return textarea;
}

async function chooseResearchPromptWithReference(
  page: Page,
  skill = "data-analysis",
) {
  const textarea = await chooseResearchPrompt(page);
  await pressEditingShortcut(textarea, "start");
  await textarea.pressSequentially(`@${skill.slice(0, 3)}`);
  await page.getByRole("option").filter({ hasText: skill }).click();
  await expect(page.getByTestId("inline-skill-reference")).toBeVisible();
  const editor = page.getByRole("textbox", { name: /how can i assist you/i });
  await expect(editor).toContainText(`${skill} ${RESEARCH_PROMPT}`);
  return editor;
}

function textareaSelection(input: Locator) {
  return input.evaluate((element: HTMLTextAreaElement) => [
    element.selectionStart,
    element.selectionEnd,
  ]);
}

function inlineSelection(page: Page) {
  return page.evaluate(() => window.getSelection()?.toString());
}

function selectTextareaRange(input: Locator, start: number, end = start) {
  return input.evaluate(
    (element: HTMLTextAreaElement, range) => {
      element.setSelectionRange(range.start, range.end);
    },
    { start, end },
  );
}

async function sendComposerMessage(page: Page, input: Locator) {
  const request = page.waitForRequest("**/runs/stream", { timeout: 10_000 });
  await input.press("Enter");
  return (await request).postDataJSON().input.messages.at(-1);
}

test.describe("Inline project chat", () => {
  const project = { id: "proj-1", name: "Alpha" };
  const projectPath = `/workspace/projects/${project.id}`;

  test.beforeEach(async ({ page }) => {
    await page.route("**/api/projects/*/threads?*", (route) =>
      route.fulfill({ json: [] }),
    );
  });

  async function startProjectChat(page: Page, threadActivity = false) {
    const creates: { thread_id: string; project_id: string }[] = [];
    const runs: string[] = [];
    const api = mockLangGraphAPI(page, {
      projects: [project],
      features: { threadActivity: { available: threadActivity } },
      honorRequestedThreadId: true,
      runStreamHandler: (route) => {
        const id = runStreamThreadId(route);
        runs.push(id);
        const responseMessage = {
          type: "ai",
          id: `project-ai-${runs.length}`,
          content: `Project answer ${runs.length}`,
        };
        const saved = api.getThread(id);
        const input = [
          ...(saved?.messages ?? []),
          ...visibleRunInputMessages(route),
        ];
        api.upsertThread({
          ...saved,
          thread_id: id,
          title: "Summary",
          messages: [...input, responseMessage],
        });
        return handleRunStream(route, {}, input, {
          includeRunLocation: true,
          responseMessage,
        });
      },
    });
    page.on("request", (request) => {
      if (
        request.method() === "POST" &&
        request.url().endsWith("/api/threads")
      ) {
        creates.push(request.postDataJSON());
      }
    });

    await page.goto(projectPath);
    const input = page.getByPlaceholder(/how can i assist you/i);
    await expect(input).toBeVisible();
    await expect(page.getByText("Surprise", { exact: true })).toHaveCount(0);
    expect(creates).toHaveLength(0);
    await input.fill("Summarize the project");
    await input.press("Enter");
    await expect(page.getByText("Project answer 1")).toBeVisible();
    await expect(page).toHaveURL((url) => url.pathname === projectPath);
    expect(creates).toHaveLength(1);
    expect(creates[0]?.project_id).toBe(project.id);
    const threadId = creates[0]!.thread_id;
    expect(threadId).toBeTruthy();
    expect(runs).toEqual([threadId]);
    await expect(
      page.getByRole("link", { name: "Open full chat" }),
    ).toHaveAttribute("href", `/workspace/chats/${threadId}`);
    const row = page.locator(
      `a[data-sidebar="menu-button"][href="/workspace/chats/${threadId}"]`,
    );
    return { api, creates, input, row, runs, threadId };
  }

  test("links the first message and continues the same thread on the project page", async ({
    page,
  }) => {
    const { creates, input, runs, threadId } = await startProjectChat(page);
    await page.getByRole("tab", { name: "Settings" }).click();
    await expect(input).toBeHidden();
    await page.getByRole("tab", { name: "Chats" }).click();
    await expect(page.getByText("Project answer 1")).toBeVisible();

    await input.fill("What should we do next?");
    await input.press("Enter");
    await expect(page.getByText("Project answer 2")).toBeVisible();
    await expect(page).toHaveURL((url) => url.pathname === projectPath);
    expect(runs).toEqual([threadId, threadId]);
    expect(creates).toHaveLength(1);
  });

  test("starts a new project chat after deleting the open thread from the sidebar", async ({
    page,
  }) => {
    const { creates, input, row, runs, threadId } =
      await startProjectChat(page);
    await row.hover();
    await row.locator("..").getByRole("button", { name: "More" }).click();
    await page.getByRole("menuitem", { name: "Delete", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Delete chat" });
    await dialog.getByRole("button", { name: "Delete", exact: true }).click();
    await expect(dialog).toBeHidden();
    await expect(
      page.getByRole("link", { name: "Open full chat" }),
    ).toHaveCount(0);
    await expect(page).toHaveURL((url) => url.pathname === projectPath);

    await input.fill("Start again");
    await input.press("Enter");
    await expect(page.getByText("Project answer 2")).toBeVisible();
    expect(creates).toHaveLength(2);
    expect(creates[1]?.project_id).toBe(project.id);
    expect(creates[1]?.thread_id).not.toBe(threadId);
    expect(runs).toEqual([threadId, creates[1]?.thread_id]);
  });

  test("keeps replies unread until the Chats tab is visible again", async ({
    page,
  }) => {
    await page.clock.install();
    const firstPoll = page.waitForResponse("**/api/thread-activity*");
    const { api, row, threadId } = await startProjectChat(page, true);
    await firstPoll;
    await expect(row).toBeVisible();
    await page.getByRole("tab", { name: "Documents" }).click();
    await expect(page.getByText("Project answer 1")).toBeHidden();

    api.upsertThread({
      ...api.getThread(threadId),
      thread_id: threadId,
      unread: true,
    });
    api.pushThreadActivity({ thread_id: threadId, status: "success" });
    await page.clock.fastForward(16_000);
    const dot = row.getByTestId("thread-unread-dot");
    await expect(dot).toBeVisible();
    await page.clock.runFor(1_500);
    await expect(dot).toBeVisible();
    expect(api.readRequests).toEqual([]);

    await page.getByRole("tab", { name: "Chats" }).click();
    await expect(page.getByText("Project answer 1")).toBeVisible();
    await page.clock.runFor(1_500);
    await expect.poll(() => api.readRequests).toEqual([threadId]);
    await expect(dot).toHaveCount(0);
  });

  test("keeps a failed draft in its project without starting an unassigned run", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.addInitScript(() => localStorage.setItem("theme", "dark"));
    const other = { id: "proj-2", name: "Beta" };
    mockLangGraphAPI(page, { projects: [project, other] });
    const runs: string[] = [];
    await page.route("**/runs/stream", (route) => {
      runs.push(runStreamThreadId(route));
      return route.fallback();
    });
    await page.route("**/api/threads", (route) =>
      route.request().method() === "POST"
        ? route.fulfill({ status: 409, json: { detail: "Project archived" } })
        : route.fallback(),
    );

    await page.goto(projectPath);
    const input = page.getByPlaceholder(/how can i assist you/i);
    const draft = "Private Alpha notes";
    await input.fill(draft);
    await input.press("Enter");
    await expect(
      page.getByText(/couldn't link the chat to the project/i),
    ).toBeVisible();
    await expect(input).toHaveValue(draft);
    await expect(page).toHaveURL((url) => url.pathname === projectPath);

    await page.goto(`/workspace/projects/${other.id}`);
    await expect(input).toHaveValue("");
    expect(runs).toEqual([]);
  });
});

test.describe("Project-scoped submit staleness", () => {
  test.beforeEach(async ({ page }) => {
    // A settled conversation to switch to mid-submit. Seeded at setup (not
    // created during the test): opening a session-created thread page in the
    // mock races the empty-thread redirect, while a setup-seeded thread is
    // the stable pattern other specs rely on.
    mockLangGraphAPI(page, {
      threads: [
        {
          thread_id: MOCK_THREAD_ID,
          title: "Settled chat",
          updated_at: "2025-06-01T12:00:00Z",
        },
      ],
    });
  });

  function holdThreadCreate(page: Page) {
    let releaseCreate!: () => void;
    let markIntercepted!: () => void;
    const intercepted = new Promise<void>((resolve) => {
      markIntercepted = resolve;
    });
    const createHeld = new Promise<void>((resolve) => {
      releaseCreate = resolve;
    });
    void page.route("**/api/threads", async (route) => {
      if (route.request().method() === "POST") {
        markIntercepted();
        await createHeld;
      }
      return route.fallback();
    });
    return { intercepted, releaseCreate };
  }

  test("keeps a template restored by undo when an identical project message is dispatched", async ({
    page,
  }) => {
    const { intercepted, releaseCreate } = holdThreadCreate(page);
    const newChat = "/workspace/chats/new?project=proj-1";

    try {
      await page.goto(newChat);
      const textarea = await chooseResearchPrompt(page);
      const start = RESEARCH_PROMPT.indexOf("[topic]");
      await expect
        .poll(() => textareaSelection(textarea))
        .toEqual([start, start + 7]);

      await page.keyboard.insertText("[topic]");
      await textarea.press("Enter");
      await intercepted;

      await pressEditingShortcut(textarea, "undo");
      await expect
        .poll(() =>
          page.evaluate(() => Object.values(window.sessionStorage).join("\n")),
        )
        .toContain('"suggestionPlaceholder"');

      const submitted = page.waitForRequest("**/runs/stream");
      releaseCreate();
      const message = (await submitted).postDataJSON().input.messages.at(-1);
      expect(textFromMessageContent(message.content)).toBe(RESEARCH_PROMPT);
      await expect(page.getByText("Hello from DeerFlow!")).toBeVisible();

      await page.goto(newChat);
      await expect(textarea).toHaveValue(RESEARCH_PROMPT);
      await textarea.press("Enter");
      await expect(page.getByText(UNFINISHED_TEMPLATE_MESSAGE)).toBeVisible();
    } finally {
      releaseCreate();
    }
  });

  test("switching conversations during goal preparation drops the stale continuation", async ({
    page,
  }) => {
    // Regression: the goal PUT registers its AbortController only after the
    // project pre-create resolves, so the thread-change cleanup cannot abort
    // an in-flight prepare. Navigating away while preparation is pending
    // must drop the continuation — no goal save, composer clear, or
    // abandoned run may touch the newly opened conversation.
    const textarea = page.getByPlaceholder(/how can i assist you/i);
    const settledChat = page.getByRole("link", {
      name: "Settled chat",
      exact: true,
    });

    const goalPuts: string[] = [];
    const runStreams: string[] = [];
    page.on("request", (request) => {
      const url = request.url();
      if (
        request.method() === "PUT" &&
        /\/api\/threads\/[^/]+\/goal$/.test(url)
      ) {
        goalPuts.push(url);
      }
      if (request.method() === "POST" && url.includes("/runs/stream")) {
        runStreams.push(url);
      }
    });
    const { intercepted, releaseCreate } = holdThreadCreate(page);

    await page.goto("/workspace/chats/new?project=proj-1");
    await expect(textarea).toBeVisible({ timeout: 15_000 });
    await textarea.fill("/goal finish all tests");
    await textarea.press("Enter");
    // The project pre-create must actually be in flight before we navigate:
    // releasing a request that was never intercepted would make the
    // assertions pass without exercising the stale continuation at all.
    await intercepted;

    // Switch conversations while the project pre-create is held.
    await settledChat.click();
    await expect(page).toHaveURL(new RegExp(`/chats/${MOCK_THREAD_ID}$`));
    releaseCreate();
    // Let any stale continuation run to completion before asserting: a goal
    // PUT that fires late must still be caught.
    await page.waitForTimeout(1500);
    await expect(page.getByText("finish all tests")).toBeHidden();
    await expect.poll(() => goalPuts.length).toBe(0);
    await expect.poll(() => runStreams.length).toBe(0);
    await expect(page).toHaveURL(new RegExp(`/chats/${MOCK_THREAD_ID}$`));
  });

  test("dropping the project scope mid-submission resets the thread identity", async ({
    page,
  }) => {
    // Regression: the sidebar "New chat" link leaves /new?project=… for
    // plain /new without a pathname change, so the thread identity and the
    // submission fences keyed on `threadId` survive the navigation. The
    // abandoned submission must not start a run against the previous
    // scope's pre-created thread or rewrite the URL to it.
    const textarea = page.getByPlaceholder(/how can i assist you/i);
    const runStreams: string[] = [];
    page.on("request", (request) => {
      if (
        request.method() === "POST" &&
        request.url().includes("/runs/stream")
      ) {
        runStreams.push(request.url());
      }
    });
    const { intercepted, releaseCreate } = holdThreadCreate(page);

    await page.goto("/workspace/chats/new?project=proj-1");
    await expect(textarea).toBeVisible({ timeout: 15_000 });
    await textarea.fill("run inside the project");
    await textarea.press("Enter");
    // The project pre-create must be in flight before navigating away.
    await intercepted;

    await page.getByRole("link", { name: "New chat", exact: true }).click();
    await expect(page).toHaveURL(/\/workspace\/chats\/new$/);
    releaseCreate();

    // The stale submission must not start a run for the previous scope's
    // identity, nor rewrite the URL to it.
    await page.waitForTimeout(1500);
    await expect.poll(() => runStreams.length).toBe(0);
    await expect(page).toHaveURL(/\/workspace\/chats\/new$/);
  });
});

function textFromMessageContent(content: unknown) {
  if (typeof content === "string") {
    return content;
  }
  if (!Array.isArray(content)) {
    return undefined;
  }
  return content
    .map((block) =>
      typeof block === "object" &&
      block !== null &&
      "text" in block &&
      typeof block.text === "string"
        ? block.text
        : "",
    )
    .join("");
}

test.describe("Streaming message actions", () => {
  test("keeps a completed answer copyable while the next turn starts", async ({
    page,
  }) => {
    let streamCalls = 0;
    let releaseSecondStream!: () => void;
    const secondStreamHeld = new Promise<void>((resolve) => {
      releaseSecondStream = resolve;
    });

    const handleCopyRegressionStream = async (route: Route) => {
      streamCalls += 1;
      if (streamCalls === 2) {
        await secondStreamHeld;
      }
      return handleRunStream(route, {}, undefined, {
        responseMessage: {
          type: "ai",
          id: `copy-regression-ai-${streamCalls}`,
          content:
            streamCalls === 1 ? "First completed answer" : "Second answer",
        },
        messageMetadata: {
          langgraph_node: "agent",
          langgraph_step: streamCalls,
        },
      });
    };
    mockLangGraphAPI(page, {
      createdThreadMessages: [
        {
          type: "human",
          id: "copy-regression-human-1",
          content: "First question",
        },
        {
          type: "ai",
          id: "copy-regression-ai-1",
          content: "First completed answer",
        },
      ],
      runStreamHandler: handleCopyRegressionStream,
    });

    try {
      await page.goto("/workspace/chats/new");
      const textarea = page.getByPlaceholder(/how can i assist you/i);
      await expect(textarea).toBeVisible({ timeout: 15_000 });

      await textarea.fill("First question");
      await textarea.press("Enter");
      await expect.poll(() => streamCalls).toBe(1);
      await expect(page.getByText("First completed answer")).toBeVisible({
        timeout: 10_000,
      });

      await textarea.fill("Second question");
      await textarea.press("Enter");
      await expect.poll(() => streamCalls).toBe(2);

      const completedTurn = page
        .locator('[data-assistant-turn=""]')
        .filter({ hasText: "First completed answer" });
      await completedTurn.hover();
      await expect(
        completedTurn.getByRole("button", { name: "Copy to clipboard" }),
      ).toBeVisible();
    } finally {
      releaseSecondStream();
    }
  });
});

test("a Web file clarification uploads missing orders and submits only the stored reference", async ({
  page,
}) => {
  const question = "Please upload the orders JSON file.";
  const fields = [
    {
      name: "orders",
      label: "Orders JSON",
      type: "file",
      required: true,
      accept: [".json"],
    },
  ];
  const requestId = "clarification-upload:orders";
  const tool = {
    name: "ask_clarification",
    id: "call-orders",
    args: { question, fields },
  };
  const submissions: unknown[] = [];
  mockLangGraphAPI(page, {
    threads: [
      {
        thread_id: MOCK_THREAD_ID,
        title: "Process orders",
        messages: [
          { type: "human", id: "start", content: "Can you process the order?" },
          { type: "ai", id: "ask", content: "", tool_calls: [tool] },
          {
            type: "tool",
            id: requestId,
            name: tool.name,
            tool_call_id: tool.id,
            content: question,
            artifact: {
              human_input: {
                version: 2,
                kind: "human_input_request",
                source: tool.name,
                request_id: requestId,
                input_mode: "form",
                question,
                fields,
              },
            },
          },
        ],
      },
    ],
    runStreamHandler: (route) => {
      submissions.push(route.request().postDataJSON());
      return handleRunStream(route);
    },
  });
  const orders = '[{"order":42}]';
  await page.route(
    `**/api/threads/${MOCK_THREAD_ID}/uploads?*`,
    async (route) => {
      const params = new URL(route.request().url()).searchParams;
      expect(params.get("clarification_id")).toBe(requestId);
      expect(params.get("clarification_field")).toBe("orders");
      expect(route.request().postDataBuffer()?.toString()).toContain(orders);
      return route.fulfill({
        json: {
          success: true,
          files: [
            {
              filename: "orders_1.json",
              size: orders.length,
              clarification_receipt: "verified",
            },
          ],
        },
      });
    },
  );
  await page.goto(`/workspace/chats/${MOCK_THREAD_ID}`);
  const card = page.getByTestId("human-input-card");
  const submit = card.getByRole("button", { name: "Submit" });
  await expect(submit).toBeDisabled();
  await card.getByLabel(/Orders JSON/).setInputFiles({
    name: "orders.json",
    mimeType: "application/json",
    buffer: Buffer.from(orders),
  });
  await expect(card.getByText("orders_1.json")).toBeVisible();
  expect(submissions).toHaveLength(0);
  await submit.click();
  await expect.poll(() => submissions.length).toBe(1);
  expect(submissions[0]).toMatchObject({
    context: { client: { capabilities: { clarification_uploads: true } } },
    input: {
      messages: [
        {
          additional_kwargs: {
            human_input_response: {
              request_id: requestId,
              value: expect.stringContaining("orders_1.json"),
              uploads: {
                orders: { filename: "orders_1.json", receipt: "verified" },
              },
            },
          },
        },
      ],
    },
  });
  expect(JSON.stringify(submissions)).not.toContain("42}]");
});

test.describe("Chat workspace", () => {
  test.beforeEach(async ({ page }) => {
    mockLangGraphAPI(page);
  });

  for (const agent of [false, true]) {
    test(`inline suggestion stays out of the draft and never submits on acceptance (${agent ? "agent" : "regular"})`, async ({
      page,
    }) => {
      if (agent)
        mockLangGraphAPI(page, {
          agents: [
            { name: "test-agent", description: "Test", system_prompt: "Test" },
          ],
        });
      let runs = 0;
      let requests = 0;
      const suggestion = "Compare two examples";
      page.on("request", (request) => {
        if (
          request.method() === "POST" &&
          request.url().endsWith("/runs/stream")
        )
          runs++;
      });
      await page.route("**/api/suggestions/config", (route) =>
        route.fulfill({
          json: { enabled: true },
        }),
      );
      await page.route("**/api/threads/*/suggestions", (route) => {
        requests++;
        const body = route.request().postDataJSON();
        expect(body).not.toHaveProperty("mode");
        expect(body).not.toHaveProperty("n");
        return route.fulfill({ json: { suggestions: [suggestion] } });
      });
      await page.goto(
        agent
          ? "/workspace/agents/test-agent/chats/new"
          : "/workspace/chats/new",
      );
      const input = page.getByRole("textbox", {
        name: /how can i assist you/i,
      });
      await input.fill("Hello");
      await sendComposerMessage(page, input);
      await expect(input).toHaveAttribute("placeholder", suggestion);
      await expect(input).toHaveValue("");
      expect(runs).toBe(1);
      if (agent)
        await page.getByRole("button", { name: "Accept", exact: true }).click();
      else await input.press("Tab");
      await expect(input).toHaveValue(suggestion);
      expect(await textareaSelection(input)).toEqual([
        suggestion.length,
        suggestion.length,
      ]);
      expect(runs).toBe(1);
      expect(requests).toBe(1);
      await input.pressSequentially(" please");
      expect((await sendComposerMessage(page, input)).content).toEqual([
        { type: "text", text: suggestion + " please" },
      ]);
      expect(runs).toBe(2);
    });
  }
  test("new chat page loads with input box", async ({ page }) => {
    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });
    await expect(page.getByRole("button", { name: /load more/i })).toBeHidden();
  });

  test("shows the localized AI disclaimer", async ({ page }) => {
    await page.goto("/workspace/chats/new");
    await page.evaluate(() => {
      document.cookie = "locale=zh-CN; path=/; SameSite=Lax";
    });
    await page.reload();

    await expect(
      page.getByText("内容由AI生成，重要信息请务必核查", { exact: true }),
    ).toBeVisible({ timeout: 15_000 });
  });

  test("can type a message in the input box", async ({ page }) => {
    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    await textarea.fill("Hello, DeerFlow!");
    await expect(textarea).toHaveValue("Hello, DeerFlow!");
  });

  test("restores a draft after reload and clears it after sending", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });
    await textarea.fill("Keep this unfinished draft");

    await page.reload();

    const restoredTextarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(restoredTextarea).toHaveValue("Keep this unfinished draft");
    await restoredTextarea.press("Enter");
    await expect(page.getByText("Hello from DeerFlow!")).toBeVisible({
      timeout: 10_000,
    });

    await page.reload();
    await expect(page.getByPlaceholder(/how can i assist you/i)).toHaveValue(
      "",
    );
  });

  test("restores a repeated draft that matches the last sent prompt", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });
    await textarea.fill("Repeat this request");
    await textarea.press("Enter");
    await expect(page.getByText("Hello from DeerFlow!")).toBeVisible({
      timeout: 10_000,
    });
    await expect(textarea).toHaveValue("");

    await textarea.fill("Repeat this request");
    await expect
      .poll(() =>
        page.evaluate(() => Object.values(window.sessionStorage).join("\n")),
      )
      .toContain("Repeat this request");

    await page.reload();
    await expect(page.getByPlaceholder(/how can i assist you/i)).toHaveValue(
      "Repeat this request",
    );
  });

  test("restores an inline skill draft after reload", async ({ page }) => {
    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });
    await textarea.fill("@dat");
    await textarea.press("Enter");

    await expect(page.getByTestId("inline-skill-reference")).toBeVisible();
    const skillInput = page.getByRole("textbox", {
      name: /how can i assist you/i,
    });
    await skillInput.pressSequentially("Analyze the latest results");
    await expect
      .poll(() =>
        page.evaluate(() => Object.values(window.sessionStorage).join("\n")),
      )
      .toContain("Analyze the latest results");

    await page.reload();

    await expect(page.getByTestId("inline-skill-reference")).toBeVisible();
    await expect(
      page.getByRole("textbox", {
        name: /how can i assist you/i,
      }),
    ).toHaveText("✦data-analysis Analyze the latest results");
  });

  test("continues without draft persistence when sessionStorage is blocked", async ({
    page,
  }) => {
    let submittedText: string | undefined;
    await page.addInitScript(() => {
      const realSessionStorage = window.sessionStorage;
      Reflect.set(window, "__blockComposerDraftStorage", false);
      Object.defineProperty(window, "sessionStorage", {
        configurable: true,
        get() {
          if (Reflect.get(window, "__blockComposerDraftStorage") === true) {
            throw new DOMException("Blocked", "SecurityError");
          }
          return realSessionStorage;
        },
      });
    });
    await page.route("**/runs/stream", (route) => {
      const body = route.request().postDataJSON() as {
        input?: { messages?: Array<{ content?: unknown }> };
      };
      const content = body.input?.messages?.at(-1)?.content;
      submittedText = textFromMessageContent(content);
      return handleRunStream(route);
    });

    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });
    await page.evaluate(() => {
      Reflect.set(window, "__blockComposerDraftStorage", true);
    });
    await textarea.fill("Send while storage is blocked");
    await textarea.press("Enter");

    await expect
      .poll(() => submittedText, { timeout: 10_000 })
      .toBe("Send while storage is blocked");
    await expect(page.getByText("Hello from DeerFlow!")).toBeVisible({
      timeout: 10_000,
    });
  });

  test("does not rewrite an accepted attachment draft from a stale debounce", async ({
    page,
  }) => {
    let releaseUpload!: () => void;
    const uploadHeld = new Promise<void>((resolve) => {
      releaseUpload = resolve;
    });
    let submittedText: string | undefined;

    await page.route("**/api/threads/*/uploads", async (route) => {
      await uploadHeld;
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          success: true,
          message: "Uploaded",
          files: [
            {
              filename: "notes.txt",
              size: 12,
              path: "notes.txt",
              virtual_path: "/mnt/user-data/uploads/notes.txt",
              artifact_url: "/api/threads/test/uploads/notes.txt",
              extension: ".txt",
            },
          ],
        }),
      });
    });
    await page.route("**/runs/stream", (route) => {
      const body = route.request().postDataJSON() as {
        input?: { messages?: Array<{ content?: unknown }> };
      };
      const content = body.input?.messages?.at(-1)?.content;
      submittedText = textFromMessageContent(content);
      return handleRunStream(route);
    });

    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });
    await page.getByLabel("Upload files").setInputFiles({
      name: "notes.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("fake notes"),
    });
    await textarea.fill("Send this immediately");
    await textarea.press("Enter");

    // The attachment is still uploading, so the send is not dispatched yet:
    // the draft stays stored, and a reload or a failed upload cannot lose it.
    await page.waitForTimeout(500);
    expect(
      await page.evaluate(() =>
        Object.values(window.sessionStorage).join("\n"),
      ),
    ).toContain("Send this immediately");

    releaseUpload();
    await expect
      .poll(() => submittedText, { timeout: 10_000 })
      .toBe("Send this immediately");
    await expect(page.getByText("Hello from DeerFlow!")).toBeVisible({
      timeout: 10_000,
    });

    // Dispatch retired the draft, and nothing scheduled before it may write
    // the accepted text back.
    await page.waitForTimeout(500);
    expect(
      await page.evaluate(() =>
        Object.values(window.sessionStorage).join("\n"),
      ),
    ).not.toContain("Send this immediately");

    // A new user edit must still save, even when it repeats the accepted text.
    await page
      .getByPlaceholder(/how can i assist you/i)
      .fill("Send this immediately");
    await expect
      .poll(() =>
        page.evaluate(() => Object.values(window.sessionStorage).join("\n")),
      )
      .toContain("Send this immediately");
    await page.getByPlaceholder(/how can i assist you/i).fill("");
    await expect
      .poll(() =>
        page.evaluate(() => Object.values(window.sessionStorage).join("\n")),
      )
      .not.toContain("Send this immediately");

    await page.reload();
    await expect(page.getByPlaceholder(/how can i assist you/i)).toHaveValue(
      "",
    );
  });

  test("polishes draft input before sending", async ({ page }) => {
    let polishRequest: { text?: string; model_name?: string } | undefined;
    let submittedText: string | undefined;
    let finishPolish!: () => void;
    const polishCanFinish = new Promise<void>((resolve) => {
      finishPolish = resolve;
    });

    await page.route("**/api/input-polish", async (route) => {
      polishRequest = route.request().postDataJSON() as {
        text?: string;
        model_name?: string;
      };
      await polishCanFinish;
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          rewritten_text: "Please summarize the uploaded report clearly.",
          changed: true,
        }),
      });
    });
    await page.route("**/runs/stream", (route) => {
      const body = route.request().postDataJSON() as {
        input?: { messages?: Array<{ content?: unknown }> };
      };
      const content = body.input?.messages?.at(-1)?.content;
      if (typeof content === "string") {
        submittedText = content;
      } else if (Array.isArray(content)) {
        submittedText = content
          .map((block) =>
            typeof block === "object" &&
            block !== null &&
            "text" in block &&
            typeof block.text === "string"
              ? block.text
              : "",
          )
          .join("");
      }
      return handleRunStream(route);
    });

    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    await textarea.fill("summarize report");
    await page.getByTestId("polish-input-button").click();

    await expect
      .poll(() => polishRequest?.text, { timeout: 10_000 })
      .toBe("summarize report");
    expect(polishRequest?.model_name).toBeUndefined();
    await expect(textarea).toBeDisabled();
    await expect(page.getByText("Polishing input...")).toBeVisible();

    finishPolish();

    await expect(textarea).toHaveValue(
      "Please summarize the uploaded report clearly.",
    );
    await expect(textarea).toBeEnabled();
    await expect(page.getByTestId("polish-input-button")).toHaveAccessibleName(
      "Undo polish",
    );

    await textarea.press("Enter");

    await expect
      .poll(() => submittedText, { timeout: 10_000 })
      .toBe("Please summarize the uploaded report clearly.");
  });

  test("blocks an unfinished template both after polishing and after undo", async ({
    page,
  }) => {
    const rewritten = "Research [topic] in depth and summarize your findings.";
    await page.route("**/api/input-polish", (route) =>
      route.fulfill({
        json: { rewritten_text: rewritten, changed: true },
      }),
    );

    await page.goto("/workspace/chats/new");

    const textarea = await chooseResearchPrompt(page);
    const polishButton = page.getByTestId("polish-input-button");
    await polishButton.click();
    await expect(textarea).toHaveValue(rewritten);
    await expect(polishButton).toHaveAccessibleName("Undo polish");
    await textarea.press("Enter");
    await expect.poll(() => textareaSelection(textarea)).toEqual([9, 16]);
    await polishButton.click();

    await expect(textarea).toHaveValue(RESEARCH_PROMPT);
    await expect(polishButton).toHaveAccessibleName("Polish input");
    await textarea.press("Enter");
    const fieldStart = RESEARCH_PROMPT.indexOf("[topic]");
    await expect
      .poll(() => textareaSelection(textarea))
      .toEqual([fieldStart, fieldStart + 7]);
  });

  test("keeps the template when a rewrite drops its unfinished field", async ({
    page,
  }) => {
    await page.route("**/api/input-polish", (route) =>
      route.fulfill({
        json: {
          rewritten_text:
            "Research email etiquette and summarize the findings.",
          changed: true,
        },
      }),
    );
    await page.goto("/workspace/chats/new");
    const textarea = await chooseResearchPrompt(page);
    const fieldStart = RESEARCH_PROMPT.indexOf("[topic]");
    const fieldRange = [fieldStart, fieldStart + 7];

    await page.getByTestId("polish-input-button").click();
    await expect(textarea).toBeEnabled();
    await expect(textarea).toHaveValue(RESEARCH_PROMPT);
    await expect(page.getByText(UNFINISHED_TEMPLATE_MESSAGE)).toBeVisible();
    await expect(textarea).toBeFocused();
    await expect.poll(() => textareaSelection(textarea)).toEqual(fieldRange);
    await pressEditingShortcut(textarea, "end");
    await textarea.press("Enter");
    await expect.poll(() => textareaSelection(textarea)).toEqual(fieldRange);
  });

  test("polishes a template with a skill named like its field", async ({
    page,
  }) => {
    await page.route("**/api/skills", (route) =>
      route.fulfill({
        json: {
          skills: [
            {
              name: "topic",
              description: "Review material",
              category: "public",
              enabled: true,
            },
          ],
        },
      }),
    );
    const rewritten = "@topic Research [topic] and give clear examples.";
    await page.route("**/api/input-polish", (route) =>
      route.fulfill({ json: { rewritten_text: rewritten, changed: true } }),
    );
    await page.goto("/workspace/chats/new");
    const editor = await chooseResearchPromptWithReference(page, "topic");
    await page.getByTestId("polish-input-button").click();
    await expect(editor).toContainText(
      "Research [topic] and give clear examples.",
    );
    await expect(page.getByTestId("inline-skill-reference")).toHaveAttribute(
      "aria-label",
      "@topic",
    );
    await editor.press("Enter");
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");
  });

  test("cancels an in-flight polish request", async ({ page }) => {
    // Hold the polish response open so the request stays in flight while we
    // exercise the cancel affordance.
    let releasePolish!: () => void;
    const polishHeld = new Promise<void>((resolve) => {
      releasePolish = resolve;
    });
    await page.route("**/api/input-polish", async (route) => {
      await polishHeld;
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          rewritten_text: "Please summarize the uploaded report clearly.",
          changed: true,
        }),
      });
    });

    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    await textarea.fill("summarize report");
    await page.getByTestId("polish-input-button").click();

    await expect(page.getByText("Polishing input...")).toBeVisible();
    await expect(textarea).toBeDisabled();

    await page.getByTestId("cancel-polish-input-button").click();

    // Cancelling aborts the request, re-enables the composer, and leaves the
    // original draft untouched (no rewrite applied).
    await expect(page.getByText("Polishing input...")).toBeHidden();
    await expect(textarea).toBeEnabled();
    await expect(textarea).toHaveValue("summarize report");
    await expect(page.getByTestId("polish-input-button")).toHaveAccessibleName(
      "Polish input",
    );

    releasePolish();
  });

  test("keeps the new template when a different draft is being polished", async ({
    page,
  }) => {
    let releasePolish!: () => void;
    const polishHeld = new Promise<void>((resolve) => {
      releasePolish = resolve;
    });
    await page.route("**/api/input-polish", async (route) => {
      await polishHeld;
      return route.fulfill({
        json: { rewritten_text: "Summarize the report.", changed: true },
      });
    });

    await page.goto("/workspace/chats/new");
    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await textarea.fill("summarize report");
    try {
      const polishRequest = page.waitForRequest("**/api/input-polish");
      await page.getByTestId("polish-input-button").click();
      await polishRequest;
      await expect(textarea).toBeDisabled();

      await page.getByRole("button", { name: "Collect", exact: true }).click();
      await expect(textarea).toBeEnabled();
      await expect(textarea).toHaveValue(
        "Collect data from [source] and create a report.",
      );
      await textarea.press("Enter");
      await expect(
        page.getByText("Replace the suggestion placeholder before sending."),
      ).toBeVisible();
    } finally {
      releasePolish();
    }
  });

  test("suggests only builtin commands after a leading slash", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");
    const input = page.getByPlaceholder(/how can i assist you/i);
    await input.fill("/");
    const list = page.getByRole("listbox", { name: "Command suggestions" });
    await expect(list.getByRole("option")).toHaveCount(2);
    await expect(list.getByRole("option", { name: /^\/goal / })).toBeVisible();
    await expect(
      list.getByRole("option", { name: /^\/compact / }),
    ).toBeVisible();
    await input.fill("/dat");
    await expect(list).toBeHidden();
    await expect(page.getByTestId("inline-skill-reference")).toBeHidden();
  });

  test("submits a legacy skill query literally without choosing a skill", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");
    const input = page.getByPlaceholder(/how can i assist you/i);
    await input.fill("/dat");
    const request = page.waitForRequest((request) =>
      request.url().includes("/runs/stream"),
    );
    await input.press("Enter");
    const body = (await request).postDataJSON();
    const message = body.input.messages.at(-1);
    expect(textFromMessageContent(message.content)).toBe("/dat");
    expect(message.additional_kwargs?.skill_references).toBeUndefined();
  });

  test("selects a skill named after a builtin through the mention picker", async ({
    page,
  }) => {
    await page.route("**/api/skills", (route) =>
      route.fulfill({
        json: {
          skills: [
            {
              name: "compact",
              description: "A compact skill",
              category: "custom",
              enabled: true,
            },
            {
              name: "status",
              description: "A status skill",
              category: "custom",
              enabled: true,
            },
            {
              name: "a--b",
              description: "An invalid skill name",
              category: "custom",
              enabled: true,
            },
          ],
        },
      }),
    );
    let compactCalls = 0;
    await page.route("**/api/threads/*/compact", (route) => {
      compactCalls += 1;
      return route.fulfill({ json: {} });
    });
    await page.goto("/workspace/chats/new");
    const input = page.getByRole("textbox", { name: /how can i assist you/i });
    await input.fill("@");
    await expect(
      page.getByRole("option", { name: "compact A compact skill" }),
    ).toBeVisible();
    await expect(
      page.getByRole("option", { name: "status A status skill" }),
    ).toBeHidden();
    await expect(
      page.getByRole("option", { name: "a--b An invalid skill name" }),
    ).toBeHidden();
    await input.fill("@comp");
    await page.getByRole("option", { name: "compact A compact skill" }).click();
    await expect(page.getByTestId("inline-skill-reference")).toHaveText(
      "✦compact",
    );
    await input.pressSequentially("Analyze this");
    const request = page.waitForRequest((request) =>
      request.url().includes("/runs/stream"),
    );
    await input.press("Enter");
    const message = (await request).postDataJSON().input.messages.at(-1);
    expect(textFromMessageContent(message.content)).toBe(
      "@compact Analyze this",
    );
    expect(message.additional_kwargs.skill_references).toEqual(["compact"]);
    expect(compactCalls).toBe(0);
  });

  test("selects a goal command after removing an inline skill", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");
    const input = page.getByRole("textbox", { name: /how can i assist you/i });
    await input.fill("@dat");
    await page.getByRole("option", { name: /data-analysis/i }).click();
    await input.press("ControlOrMeta+A");
    await input.press("Backspace");
    await expect(page.getByTestId("inline-skill-reference")).toBeHidden();
    await input.pressSequentially("/go");
    await input.press("Enter");
    await input.pressSequentially("finish the tests");
    await expect(input).toHaveText("/goal finish the tests");
    const goalRequest = page.waitForRequest(
      (request) =>
        request.method() === "PUT" && request.url().endsWith("/goal"),
    );
    await input.press("Enter");
    expect((await goalRequest).postDataJSON()).toEqual({
      objective: "finish the tests",
    });
  });

  test("compact commands call the context endpoint without starting a run", async ({
    page,
  }) => {
    mockLangGraphAPI(page, {
      threads: [
        {
          thread_id: MOCK_THREAD_ID,
          title: "Existing chat",
          messages: [
            { id: "existing-task", type: "human", content: "A first task" },
          ],
        },
      ],
    });
    let compactCalls = 0;
    let streamCalls = 0;
    page.on("request", (request) => {
      if (request.method() === "POST" && request.url().includes("/runs/stream"))
        streamCalls += 1;
    });
    await page.route("**/api/threads/*/compact", (route) => {
      compactCalls += 1;
      return route.fulfill({ json: { compacted: true } });
    });
    await page.goto(`/workspace/chats/${MOCK_THREAD_ID}`);
    const input = page.getByRole("textbox", { name: /how can i assist you/i });
    await expect(input).toBeVisible();
    for (const [index, command] of ["/compact", "/context compact"].entries()) {
      await input.fill(command);
      if (command === "/compact") {
        await input.press("Enter");
        await expect(input).toHaveValue("/compact ");
      }
      await input.press("Enter");
      await expect.poll(() => compactCalls).toBe(index + 1);
      await expect(input).toHaveValue("");
    }
    expect(streamCalls).toBe(0);
  });

  test("goal command sets a goal and starts an agent run", async ({ page }) => {
    let streamCalls = 0;
    await page.goto("/workspace/chats/new");
    await page.route("**/runs/stream", (route) => {
      streamCalls += 1;
      return route.fallback();
    });

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    await textarea.fill("/go");
    await expect(page.getByRole("option", { name: /goal/i })).toBeVisible();

    await textarea.fill("/goal finish all tests");
    await textarea.press("Enter");

    await expect(
      page.locator("span.font-medium", { hasText: "finish all tests" }),
    ).toBeVisible();
    await expect.poll(() => streamCalls).toBe(1);
    await expect(page.getByText("Hello from DeerFlow!")).toBeVisible();
  });
  test("goal command assigns the project before saving the goal", async ({
    page,
  }) => {
    // Regression: the goal PUT endpoint materializes a missing thread row
    // itself, so the project-scoped thread create must land first — an
    // unassigned row would make the later idempotent createThread return it
    // without assigning the requested project.
    const events: string[] = [];
    let createProjectId: string | null = null;
    page.on("request", (request) => {
      const url = request.url();
      if (request.method() === "POST" && url.endsWith("/api/threads")) {
        events.push("create-thread");
        createProjectId =
          (request.postDataJSON() as { project_id?: string } | null)
            ?.project_id ?? null;
      }
      if (
        request.method() === "PUT" &&
        /\/api\/threads\/[^/]+\/goal$/.test(url)
      ) {
        events.push("save-goal");
      }
    });

    await page.goto("/workspace/chats/new?project=proj-1");
    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    await textarea.fill("/goal finish all tests");
    await textarea.press("Enter");

    await expect(
      page.locator("span.font-medium", { hasText: "finish all tests" }),
    ).toBeVisible();
    expect(createProjectId).toBe("proj-1");
    expect(events.slice(0, 2)).toEqual(["create-thread", "save-goal"]);
  });

  test("goal command keeps the welcome header clear of the goal status", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    await textarea.fill(
      "/goal finish a small repo check and report the result",
    );
    await textarea.press("Enter");

    const goal = page.locator("span.font-medium", {
      hasText: "finish a small repo check",
    });
    await expect(goal).toBeVisible();
    await expect(page.getByText(/welcome to/i)).toBeHidden();

    const overlaps = await page.evaluate(() => {
      const welcome = [...document.querySelectorAll("p")].find((el) =>
        el.textContent?.toLowerCase().includes("welcome to"),
      );
      const goal = [...document.querySelectorAll("span")].find((el) =>
        el.textContent?.includes(
          "finish a small repo check and report the result",
        ),
      );
      if (!welcome || !goal) {
        return false;
      }
      const welcomeRect = welcome.getBoundingClientRect();
      const goalRect = goal.getBoundingClientRect();
      return !(
        welcomeRect.right < goalRect.left ||
        goalRect.right < welcomeRect.left ||
        welcomeRect.bottom < goalRect.top ||
        goalRect.bottom < welcomeRect.top
      );
    });
    expect(overlaps).toBe(false);
  });

  test("uses arrow keys to navigate command suggestions before prompt history", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    await textarea.fill("/");

    const goal = page.getByRole("option", {
      name: /^\/goal /,
    });
    const compact = page.getByRole("option", {
      name: /^\/compact /,
    });
    await expect(goal).toBeVisible();
    await expect(compact).toBeVisible();
    await expect(goal).toHaveAttribute("aria-selected", "true");

    await textarea.press("ArrowDown");

    await expect(textarea).toHaveValue("/");
    await expect(goal).toHaveAttribute("aria-selected", "false");
    await expect(compact).toHaveAttribute("aria-selected", "true");

    await textarea.press("ArrowUp");

    await expect(textarea).toHaveValue("/");
    await expect(goal).toHaveAttribute("aria-selected", "true");
    await expect(compact).toHaveAttribute("aria-selected", "false");

    await textarea.press("ArrowDown");
    await textarea.press("Enter");

    await expect(textarea).toHaveValue("/compact ");
  });

  test("keeps a template draft restored while browsing prompt history", async ({
    page,
  }) => {
    const previousPrompt = "A previous research request";
    mockLangGraphAPI(page, {
      threads: [
        {
          thread_id: MOCK_THREAD_ID,
          title: "Existing chat",
          messages: [
            { id: "first-task", type: "human", content: previousPrompt },
          ],
        },
      ],
    });
    const field = "[topic]";
    const start = RESEARCH_PROMPT.indexOf(field);
    await page.addInitScript(
      ({ key, draft }) => sessionStorage.setItem(key, JSON.stringify(draft)),
      {
        key: buildComposerDraftKey({
          userId: "default",
          threadId: MOCK_THREAD_ID,
        }),
        draft: {
          version: 1,
          text: RESEARCH_PROMPT,
          skillName: null,
          suggestionPlaceholder: {
            start,
            end: start + field.length,
            text: field,
          },
        },
      },
    );

    let releaseSkills!: () => void;
    const skillsReady = new Promise<void>((resolve) => {
      releaseSkills = resolve;
    });
    await page.route("**/api/skills", async (route) => {
      await skillsReady;
      await route.fallback();
    });
    let streamCalls = 0;
    page.on("request", (request) => {
      if (request.url().endsWith("/runs/stream")) streamCalls++;
    });

    try {
      await page.goto(`/workspace/chats/${MOCK_THREAD_ID}`);
      await expect(
        page.getByText(previousPrompt, { exact: true }),
      ).toBeVisible();
      const textarea = page.getByPlaceholder(/how can i assist you/i);
      await expect(textarea).toHaveValue("");
      await textarea.press("ArrowUp");
      await expect(textarea).toHaveValue(previousPrompt);

      releaseSkills();
      await expect(textarea).toHaveValue(RESEARCH_PROMPT);
      await textarea.press("ArrowUp");
      await textarea.press("ArrowDown");
      await expect(textarea).toHaveValue(RESEARCH_PROMPT);
      await textarea.press("Enter");
      await expect(page.getByText(UNFINISHED_TEMPLATE_MESSAGE)).toBeVisible();
      await expect
        .poll(() => textareaSelection(textarea))
        .toEqual([start, start + field.length]);
      expect(streamCalls).toBe(0);
    } finally {
      releaseSkills();
    }
  });

  test("keeps Shift+Enter as newline while command suggestions are visible", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    await textarea.fill("/go");
    await expect(page.getByRole("option", { name: /^\/goal / })).toBeVisible();

    await textarea.press("Shift+Enter");

    await expect(textarea).toHaveValue("/go\n");
    await expect(page.getByRole("option", { name: /^\/goal / })).toBeHidden();
  });

  test("does not suggest commands for slash text away from the prompt start", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    await textarea.fill("please /goal");

    await expect(page.getByRole("option", { name: /^\/goal / })).toBeHidden();
  });

  test("sending a message triggers API call and shows response", async ({
    page,
  }) => {
    let submittedContent: unknown;
    await page.route("**/runs/stream", (route) => {
      submittedContent = route
        .request()
        .postDataJSON()
        .input.messages.at(-1).content;
      return handleRunStream(route);
    });

    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    const text = "请写一封邮件模板，保留 [主题] 作为字段。";
    await textarea.fill(text);
    await textarea.press("Enter");

    await expect
      .poll(() => submittedContent, { timeout: 10_000 })
      .toContainEqual({ type: "text", text });

    // The AI response should appear in the chat
    await expect(page.getByText("Hello from DeerFlow!")).toBeVisible({
      timeout: 10_000,
    });
  });

  test("blocks an unfinished suggestion template after reloading until replaced", async ({
    page,
  }) => {
    let streamCalled = false;
    page.on("request", (request) => {
      if (request.url().endsWith("/runs/stream")) streamCalled = true;
    });

    await page.goto("/workspace/chats/new");
    const textarea = await chooseResearchPrompt(page);
    await selectTextareaRange(textarea, RESEARCH_PROMPT.indexOf("[topic]"));
    await page.keyboard.insertText("[topic] ");
    await pressEditingShortcut(textarea, "start");
    await page.keyboard.insertText("Please: ");

    await page.reload();
    const incomplete = `Please: ${RESEARCH_PROMPT.replace("[topic]", "[topic] [topic]")}`;
    await expect(textarea).toHaveValue(incomplete);

    const fieldStart = incomplete.lastIndexOf("[topic]");
    const fieldRange = [fieldStart, fieldStart + "[topic]".length];
    await textarea.press("Enter");
    await expect(page.getByText(UNFINISHED_TEMPLATE_MESSAGE)).toBeVisible();
    await expect.poll(() => textareaSelection(textarea)).toEqual(fieldRange);
    expect(streamCalled).toBe(false);

    await page.keyboard.insertText("AI agents");
    await pressEditingShortcut(textarea, "undo");
    await expect(textarea).toHaveValue(incomplete);
    await textarea.press("Enter");
    await expect.poll(() => textareaSelection(textarea)).toEqual(fieldRange);
    expect(streamCalled).toBe(false);

    await pressEditingShortcut(textarea, "redo");
    await pressEditingShortcut(textarea, "end");
    await page.keyboard.insertText(" Use [topic] as the heading.");
    const filled =
      "Please: Conduct a deep dive research on [topic] AI agents, and summarize the findings. Use [topic] as the heading.";
    await expect(textarea).toHaveValue(filled);

    const message = await sendComposerMessage(page, textarea);
    expect(textFromMessageContent(message.content)).toBe(filled);
  });

  test("blocks retyping the closing bracket but sends after replacing the full field with identical text", async ({
    page,
  }) => {
    let streamCalls = 0;
    page.on("request", (request) => {
      if (request.url().endsWith("/runs/stream")) streamCalls++;
    });

    await page.goto("/workspace/chats/new");
    const textarea = await chooseResearchPrompt(page);
    const field = "[topic]";
    const start = RESEARCH_PROMPT.indexOf(field);
    const end = start + field.length;
    await selectTextareaRange(textarea, end - 1, end);
    await textarea.press("]");
    await expect(textarea).toHaveValue(RESEARCH_PROMPT);

    await textarea.press("Enter");
    await expect(page.getByText(UNFINISHED_TEMPLATE_MESSAGE)).toBeVisible();
    await expect.poll(() => textareaSelection(textarea)).toEqual([start, end]);
    expect(streamCalls).toBe(0);

    await page.keyboard.insertText(field);
    await expect(textarea).toHaveValue(RESEARCH_PROMPT);
    const message = await sendComposerMessage(page, textarea);
    expect(textFromMessageContent(message.content)).toBe(RESEARCH_PROMPT);
    expect(streamCalls).toBe(1);
  });

  for (const operation of [
    "replacing a selection",
    "pressing Delete twice",
  ] as const) {
    test(`keeps the template unfinished after changing adjacent punctuation by ${operation}`, async ({
      page,
    }) => {
      let streamCalls = 0;
      page.on("request", (request) => {
        if (request.url().endsWith("/runs/stream")) streamCalls++;
      });

      await page.goto("/workspace/chats/new");
      const textarea = await chooseResearchPrompt(page);
      const field = "[topic]";
      const start = RESEARCH_PROMPT.indexOf(field);
      const end = start + field.length;
      const editedPrompt = RESEARCH_PROMPT.replace(`${field},`, `${field}:`);
      if (operation === "pressing Delete twice") {
        await selectTextareaRange(textarea, end - 1);
        await textarea.press("Delete");
        await textarea.press("Delete");
        await expect(textarea).toHaveValue(RESEARCH_PROMPT.replace("],", ""));
      } else {
        await selectTextareaRange(textarea, end - 1, end + 1);
      }
      await page.keyboard.insertText("]:");
      await expect(textarea).toHaveValue(editedPrompt);

      await textarea.press("Enter");
      await expect(page.getByText(UNFINISHED_TEMPLATE_MESSAGE)).toBeVisible();
      await expect
        .poll(() => textareaSelection(textarea))
        .toEqual([start, end]);
      expect(streamCalls).toBe(0);

      await page.keyboard.insertText(field);
      const message = await sendComposerMessage(page, textarea);
      expect(textFromMessageContent(message.content)).toBe(editedPrompt);
      expect(streamCalls).toBe(1);
    });
  }

  for (const edit of ["deletion", "composition"] as const) {
    test(`keeps the Chinese template unfinished after restoring the bracket during ${edit}`, async ({
      page,
      context,
      baseURL,
    }) => {
      await context.addCookies([
        { name: "locale", value: "zh-CN", url: baseURL! },
      ]);

      let streamCalls = 0;
      page.on("request", (request) => {
        if (request.url().endsWith("/runs/stream")) streamCalls++;
      });

      await page.goto("/workspace/chats/new");
      await page.getByRole("button", { name: "研究", exact: true }).click();
      const textarea = page.getByPlaceholder("今天我能为你做些什么？");
      const prompt = "深入浅出的研究一下[主题]，并总结发现。";
      const field = "[主题]";
      const start = prompt.indexOf(field);
      const end = start + field.length;
      await expect(textarea).toHaveValue(prompt);
      await selectTextareaRange(textarea, end - 1, end + 1);

      if (edit === "deletion") {
        await textarea.press("Backspace");
        await expect(textarea).toHaveValue(prompt.replace("]，", ""));
        await page.keyboard.insertText("],,");
      } else {
        const cdp = await context.newCDPSession(page);
        await cdp.send("Input.imeSetComposition", {
          text: ",,",
          selectionStart: 2,
          selectionEnd: 2,
        });
        await cdp.send("Input.insertText", { text: "],," });
      }
      const editedPrompt = prompt.replace("]，", "],,");
      await expect(textarea).toHaveValue(editedPrompt);

      const send = page.getByRole("button", { name: "发送", exact: true });
      await send.click();
      await expect(
        page.getByText("发送前请先填写建议模板中的占位内容。"),
      ).toBeVisible();
      await expect
        .poll(() => textareaSelection(textarea))
        .toEqual([start, end]);
      expect(streamCalls).toBe(0);

      await page.keyboard.insertText(field);
      const submitted = page.waitForRequest("**/runs/stream");
      await send.click();
      const message = (await submitted).postDataJSON().input.messages.at(-1);
      expect(textFromMessageContent(message.content)).toBe(editedPrompt);
      expect(streamCalls).toBe(1);
    });
  }

  test("selects the research field in the suggestion click before the next frame", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");

    const research = page.getByRole("button", {
      name: "Research",
      exact: true,
    });
    const selectedText = await research.evaluate((button) => {
      (button as HTMLButtonElement).click();
      const input = button.ownerDocument.activeElement;
      return input instanceof HTMLTextAreaElement
        ? input.value.slice(input.selectionStart, input.selectionEnd)
        : null;
    });

    expect(selectedText).toBe("[topic]");
  });

  test("focuses the template field after closing the Create menu", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");
    const textarea = page.getByPlaceholder(/how can i assist you/i);
    const create = page.getByRole("button", { name: "Create", exact: true });
    await create.press("Enter");
    await page
      .getByRole("menuitem", { name: "Webpage", exact: true })
      .press("Enter");
    await expect(textarea).toHaveValue("Create a webpage about [topic]");
    await expect(textarea).toBeFocused();
    await page.keyboard.type("solar energy");
    await expect(textarea).toHaveValue("Create a webpage about solar energy");
  });

  test("selects the unfinished field after replacing a duplicate in the inline editor", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");
    const editor = await chooseResearchPromptWithReference(page);
    await editor.press("Enter");
    await expect(page.getByText(UNFINISHED_TEMPLATE_MESSAGE)).toBeVisible();
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");

    await editor.press("ArrowLeft");
    await editor.press("Shift+Enter");
    await page.keyboard.insertText("[topic]");
    await editor.press("Shift+Enter");
    const duplicate = "\n[topic]\n";
    let charactersToSelect = duplicate.length;
    while (charactersToSelect > 0) {
      await editor.press("Shift+ArrowLeft");
      charactersToSelect--;
    }
    await expect.poll(() => inlineSelection(page)).toBe(duplicate);
    await editor.press("Shift+Enter");
    await editor.press("Enter");
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");

    await page.keyboard.insertText("AI agents");
    const message = await sendComposerMessage(page, editor);
    expect(textFromMessageContent(message.content)).toBe(
      "@data-analysis Conduct a deep dive research on \nAI agents, and summarize the findings.",
    );
  });

  test("keeps the original field when undo and redo restore an adjacent duplicate", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");
    const textarea = await chooseResearchPrompt(page);
    const field = "[topic]";
    const start = RESEARCH_PROMPT.indexOf(field);
    const withDuplicate = RESEARCH_PROMPT.replace(field, `${field}${field}`);
    await selectTextareaRange(textarea, start);
    await page.keyboard.insertText(field);
    await expect(textarea).toHaveValue(withDuplicate);
    await textarea.press("ControlOrMeta+A");
    await pressEditingShortcut(textarea, "undo");
    await expect(textarea).toHaveValue(RESEARCH_PROMPT);
    await textarea.press("Enter");
    await expect
      .poll(() => textareaSelection(textarea))
      .toEqual([start, start + field.length]);
    await pressEditingShortcut(textarea, "end");
    await pressEditingShortcut(textarea, "redo");
    await expect(textarea).toHaveValue(withDuplicate);

    await textarea.press("Enter");
    const originalRange = [start + field.length, start + 2 * field.length];
    await expect.poll(() => textareaSelection(textarea)).toEqual(originalRange);

    await selectTextareaRange(textarea, start, start + field.length);
    await textarea.press("Backspace");
    await expect(textarea).toHaveValue(RESEARCH_PROMPT);
    await pressEditingShortcut(textarea, "end");
    await pressEditingShortcut(textarea, "undo");
    await expect(textarea).toHaveValue(withDuplicate);

    await textarea.press("Enter");
    await expect.poll(() => textareaSelection(textarea)).toEqual(originalRange);
  });

  test("blocks an unfinished template after toggling a reference from the opposite side of its field", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");
    const editor = await chooseResearchPromptWithReference(page);
    const skill = page.getByRole("option", { name: /data-analysis/i });
    await pressEditingShortcut(editor, "end");
    await editor.pressSequentially(" @dat");
    await expect(skill).toHaveAttribute("aria-selected", "true");
    await skill.click();
    await expect(page.getByTestId("inline-skill-reference")).toBeHidden();
    await expect(editor).toContainText("[topic]");

    await editor.press("Enter");
    await expect(page.getByText(UNFINISHED_TEMPLATE_MESSAGE)).toBeVisible();
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");
  });

  test("restores an unfinished field after undoing a multiline paste in the inline editor", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");
    const editor = await chooseResearchPromptWithReference(page);
    await editor.press("Enter");
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");

    const pasted = "AI agents\nincluding <examples> & limitations";
    await editor.evaluate((element, text) => {
      const clipboardData = new DataTransfer();
      clipboardData.setData("text/plain", text);
      clipboardData.setData(
        "text/html",
        "<strong>Rich clipboard text</strong>",
      );
      element.dispatchEvent(
        new ClipboardEvent("paste", {
          bubbles: true,
          cancelable: true,
          clipboardData,
        }),
      );
    }, pasted);
    await expect(editor).toContainText("including <examples> & limitations");
    await pressEditingShortcut(editor, "undo");
    await expect(editor).toContainText("[topic]");
    await pressEditingShortcut(editor, "end");
    await editor.press("Enter");
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");

    await pressEditingShortcut(editor, "redo");
    const message = await sendComposerMessage(page, editor);
    expect(textFromMessageContent(message.content)).toBe(
      `@data-analysis Conduct a deep dive research on ${pasted}, and summarize the findings.`,
    );
  });

  test("restores the unfinished inline field after undoing a line break", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");
    const editor = await chooseResearchPromptWithReference(page);
    await editor.press("Enter");
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");

    await editor.press("Shift+Enter");
    await expect(editor).not.toContainText("[topic]");
    await pressEditingShortcut(editor, "undo");
    await expect(editor).toContainText("[topic]");
    await editor.press("Enter");
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");

    await pressEditingShortcut(editor, "redo");
    await pressEditingShortcut(editor, "end");
    await editor.press("Shift+Enter");
    await page.keyboard.insertText("Add examples.");
    const message = await sendComposerMessage(page, editor);
    expect(textFromMessageContent(message.content)).toBe(
      "@data-analysis Conduct a deep dive research on \n, and summarize the findings.\nAdd examples.",
    );
  });

  test("restores the unfinished inline field after undoing consecutive deletions", async ({
    page,
  }) => {
    let streamCalled = false;
    page.on("request", (request) => {
      if (request.url().endsWith("/runs/stream")) streamCalled = true;
    });
    await page.goto("/workspace/chats/new");
    const editor = await chooseResearchPromptWithReference(page);
    await editor.press("Enter");
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");
    await editor.press("ArrowRight");
    await editor.press("ArrowRight");
    await editor.press("Backspace");
    await editor.press("Backspace");
    await expect(editor).toContainText("[topic and");

    await pressEditingShortcut(editor, "undo");
    await expect(editor).toContainText("[topic], and");
    await editor.press("Enter");
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");
    expect(streamCalled).toBe(false);
  });

  test("restores the original inline field after undoing a replacement grouped with typing", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");
    const editor = await chooseResearchPromptWithReference(page);
    await editor.press("Enter");
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");
    await page.keyboard.type("[topic] details");
    await expect(editor).toContainText("[topic] details,");

    await pressEditingShortcut(editor, "undo");
    await expect(editor).toContainText(RESEARCH_PROMPT);
    await pressEditingShortcut(editor, "end");
    await editor.press("Enter");
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");

    await pressEditingShortcut(editor, "redo");
    const message = await sendComposerMessage(page, editor);
    expect(textFromMessageContent(message.content)).toBe(
      `@data-analysis ${RESEARCH_PROMPT.replace("[topic]", "[topic] details")}`,
    );
  });

  test("keeps an unfinished field when dragging it within the inline editor", async ({
    page,
  }) => {
    let streamCalls = 0;
    page.on("request", (request) => {
      if (request.url().endsWith("/runs/stream")) streamCalls++;
    });
    await page.goto("/workspace/chats/new");
    const editor = await chooseResearchPromptWithReference(page);
    await editor.press("Enter");
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");
    const { source, destination } = await editor.evaluate((element) => {
      element.addEventListener(
        "dragstart",
        () => element.setAttribute("data-test-drag-started", "true"),
        { once: true },
      );
      const selection = window.getSelection()!.getRangeAt(0);
      const field = selection.getBoundingClientRect();
      const lastCharacter = selection.cloneRange();
      lastCharacter.selectNodeContents(element);
      const text = element.lastChild!;
      lastCharacter.setStart(text, text.textContent!.length - 1);
      const end = lastCharacter.getBoundingClientRect();
      return {
        source: { x: field.x + field.width / 2, y: field.y + field.height / 2 },
        destination: { x: end.right + 2, y: end.y + end.height / 2 },
      };
    });
    await page.mouse.move(source.x, source.y);
    await page.mouse.down();
    try {
      // macOS Chromium needs a press before starting a native text drag.
      if (isMac) await page.waitForTimeout(250);
      await page.mouse.move(destination.x, destination.y, { steps: 18 });
      await page.mouse.move(destination.x + 1, destination.y);
      await expect(editor).toHaveAttribute("data-test-drag-started", "true");
    } finally {
      await page.mouse.up();
    }
    await expect(editor).toContainText(/findings\.\s*\[topic\]\s*$/);
    await expect(editor).not.toContainText("research on [topic],");

    await pressEditingShortcut(editor, "end");
    await editor.press("Enter");
    await expect.poll(() => inlineSelection(page)).toBe("[topic]");
    expect(streamCalls).toBe(0);
  });

  test("keeps a manual field sendable after undoing an unrelated edit", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");
    const textarea = await chooseResearchPrompt(page);
    const start = RESEARCH_PROMPT.indexOf("[topic]");
    await selectTextareaRange(textarea, start, start + "[topic]".length);
    await page.keyboard.insertText("gardening");
    await selectTextareaRange(textarea, start, start + "gardening".length);
    await page.keyboard.insertText("[topic]");

    await pressEditingShortcut(textarea, "end");
    await page.keyboard.insertText(" Include sources.");
    await pressEditingShortcut(textarea, "undo");
    await expect(textarea).toHaveValue(RESEARCH_PROMPT);

    const message = await sendComposerMessage(page, textarea);
    expect(textFromMessageContent(message.content)).toBe(RESEARCH_PROMPT);
  });

  for (const replacement of ["[topic] details", "details [topic]"]) {
    test(`keeps a longer manual replacement sendable after redo (${replacement})`, async ({
      page,
    }) => {
      await page.goto("/workspace/chats/new");
      const textarea = await chooseResearchPrompt(page);
      const start = RESEARCH_PROMPT.indexOf("[topic]");
      const filled = RESEARCH_PROMPT.replace("[topic]", replacement);
      await selectTextareaRange(textarea, start, start + "[topic]".length);
      await page.keyboard.insertText(replacement);
      await expect(textarea).toHaveValue(filled);

      await pressEditingShortcut(textarea, "undo");
      await expect(textarea).toHaveValue(RESEARCH_PROMPT);
      await textarea.press("Enter");
      await expect(page.getByText(UNFINISHED_TEMPLATE_MESSAGE)).toBeVisible();

      await pressEditingShortcut(textarea, "redo");
      await expect(textarea).toHaveValue(filled);
      const message = await sendComposerMessage(page, textarea);
      expect(textFromMessageContent(message.content)).toBe(filled);
    });
  }

  test("sends an identical manual field after undoing and redoing multiple edits", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");
    const textarea = await chooseResearchPrompt(page);
    const field = "[topic]";
    const start = RESEARCH_PROMPT.indexOf(field);
    await expect
      .poll(() => textareaSelection(textarea))
      .toEqual([start, start + field.length]);

    const prefix = "Please: ";
    const draft = prefix + RESEARCH_PROMPT;
    await pressEditingShortcut(textarea, "start");
    await page.keyboard.insertText(prefix);
    await expect(textarea).toHaveValue(draft);
    await selectTextareaRange(
      textarea,
      prefix.length + start,
      prefix.length + start + field.length,
    );
    await page.keyboard.insertText(field);
    await pressEditingShortcut(textarea, "end");
    await pressEditingShortcut(textarea, "undo");
    await textarea.press("Enter");
    await expect(page.getByText(UNFINISHED_TEMPLATE_MESSAGE)).toBeVisible();

    await pressEditingShortcut(textarea, "undo");
    await expect(textarea).toHaveValue(RESEARCH_PROMPT);
    await pressEditingShortcut(textarea, "redo");
    await expect(textarea).toHaveValue(draft);
    await pressEditingShortcut(textarea, "end");
    await pressEditingShortcut(textarea, "redo");
    const message = await sendComposerMessage(page, textarea);
    expect(textFromMessageContent(message.content)).toBe(draft);
  });

  test("slash skill command is submitted as normal chat text", async ({
    page,
  }) => {
    const slashCommand = "/data-analysis analyze uploads/foo.csv";
    let submittedText: string | undefined;
    await page.route("**/runs/stream", (route) => {
      const body = route.request().postDataJSON() as {
        input?: { messages?: Array<{ content?: unknown }> };
      };
      const content = body.input?.messages?.at(-1)?.content;
      if (typeof content === "string") {
        submittedText = content;
      } else if (Array.isArray(content)) {
        submittedText = content
          .map((block) =>
            typeof block === "object" &&
            block !== null &&
            "text" in block &&
            typeof block.text === "string"
              ? block.text
              : "",
          )
          .join("");
      }
      return handleRunStream(route);
    });

    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    await textarea.fill(slashCommand);
    await textarea.press("Enter");

    await expect
      .poll(() => submittedText, { timeout: 10_000 })
      .toBe(slashCommand);
    await expect(page.getByText("Hello from DeerFlow!")).toBeVisible({
      timeout: 10_000,
    });
  });

  test("slash skill command with attachment preserves command text and file metadata", async ({
    page,
  }) => {
    const slashCommand = "/data-analysis analyze report.docx";
    let uploadCalled = false;
    let submittedText: string | undefined;
    let submittedFiles:
      | Array<{ filename?: string; path?: string; status?: string }>
      | undefined;

    await page.route("**/api/threads/*/uploads", async (route) => {
      uploadCalled = true;
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          success: true,
          message: "Uploaded",
          files: [
            {
              filename: "report.docx",
              size: 12,
              path: "report.docx",
              virtual_path: "/mnt/user-data/uploads/report.docx",
              artifact_url: "/api/threads/test/uploads/report.docx",
              extension: ".docx",
            },
          ],
        }),
      });
    });

    await page.route("**/runs/stream", (route) => {
      const body = route.request().postDataJSON() as {
        input?: {
          messages?: Array<{
            content?: unknown;
            additional_kwargs?: {
              files?: Array<{
                filename?: string;
                path?: string;
                status?: string;
              }>;
            };
          }>;
        };
      };
      const message = body.input?.messages?.at(-1);
      const content = message?.content;
      if (typeof content === "string") {
        submittedText = content;
      } else if (Array.isArray(content)) {
        submittedText = content
          .map((block) =>
            typeof block === "object" &&
            block !== null &&
            "text" in block &&
            typeof block.text === "string"
              ? block.text
              : "",
          )
          .join("");
      }
      submittedFiles = message?.additional_kwargs?.files;
      return handleRunStream(route);
    });

    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    await page.getByLabel("Upload files").setInputFiles({
      name: "report.docx",
      mimeType:
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
      buffer: Buffer.from("fake docx"),
    });

    await textarea.fill(slashCommand);
    await textarea.press("Enter");

    await expect.poll(() => uploadCalled, { timeout: 10_000 }).toBeTruthy();
    await expect
      .poll(() => submittedText, { timeout: 10_000 })
      .toBe(slashCommand);
    await expect
      .poll(() => submittedFiles, { timeout: 10_000 })
      .toEqual([
        {
          filename: "report.docx",
          size: 12,
          path: "/mnt/user-data/uploads/report.docx",
          status: "uploaded",
        },
      ]);
    await expect(page.getByText("Hello from DeerFlow!")).toBeVisible({
      timeout: 10_000,
    });
  });

  test("opens local files directly from the attachment button and keeps references under @", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");
    const fileChooserPromise = page.waitForEvent("filechooser");
    await page.getByTestId("add-attachments-button").click();
    const fileChooser = await fileChooserPromise;
    await expect(page.getByTestId("mention-picker")).toBeHidden();
    await fileChooser.setFiles({
      name: "local-report.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("Local attachment"),
    });
    await expect(
      page.locator("form").getByText("local-report.txt"),
    ).toBeVisible();

    await page.getByTestId("mention-button").click();
    const picker = page.getByTestId("mention-picker");
    await expect(picker).toBeVisible();
    await expect(
      picker.getByRole("option", { name: "Upload a file" }),
    ).toBeAttached();
    await expect(
      picker.getByRole("group", { name: "Skills", exact: true }),
    ).toBeVisible();
    await expect(
      page.locator("form").getByText("local-report.txt"),
    ).toBeVisible();
  });

  test("shows gateway upload limits on the attachment entry point", async ({
    page,
  }) => {
    await page.goto("/workspace/chats/new");

    const addAttachments = page.getByTestId("add-attachments-button");
    await expect(addAttachments).toBeVisible({ timeout: 15_000 });
    await addAttachments.hover();

    await expect(page.getByRole("tooltip")).toContainText("50 MiB");
    await expect(page.getByRole("tooltip")).toContainText("100 MiB");
  });

  test("shows structured upload errors as readable messages", async ({
    page,
  }) => {
    await page.route("**/api/threads/*/uploads", (route) =>
      route.fulfill({
        status: 422,
        contentType: "application/json",
        body: JSON.stringify({
          detail: [
            {
              type: "missing",
              loc: ["body", "files"],
              msg: "Field required",
              input: null,
            },
          ],
        }),
      }),
    );

    await page.goto("/workspace/chats/new");
    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    await page.getByLabel("Upload files").setInputFiles({
      name: "report.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("report"),
    });
    await textarea.fill("Summarize this report");
    await textarea.press("Enter");

    const errorToast = page
      .locator("[data-sonner-toast]")
      .filter({ hasText: "body.files: Field required" });
    await expect(errorToast).toBeVisible();
    await expect(errorToast).not.toContainText("[object Object]");
  });

  test("rejects an oversized attachment before upload", async ({ page }) => {
    let uploadCalled = false;
    await page.route("**/api/threads/*/uploads", (route) => {
      if (route.request().method() === "POST") {
        uploadCalled = true;
      }
      return route.fallback();
    });
    await page.route("**/api/threads/*/uploads/limits", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          max_files: 10,
          max_file_size: 5,
          max_total_size: 20,
        }),
      }),
    );

    await page.goto("/workspace/chats/new");
    const addAttachments = page.getByTestId("add-attachments-button");
    await addAttachments.hover();
    await expect(page.getByRole("tooltip")).toContainText("5 B");

    await page.getByLabel("Upload files").setInputFiles({
      name: "too-large.txt",
      mimeType: "text/plain",
      buffer: Buffer.from("123456"),
    });

    await expect(
      page.locator("[data-sonner-toast]").filter({ hasText: "too-large.txt" }),
    ).toBeVisible();
    await expect(page.locator("form").getByText("too-large.txt")).toBeHidden();

    const textarea = page.locator('textarea[name="message"]');
    await textarea.fill("Continue without the rejected attachment");
    await textarea.press("Enter");
    await expect(page.getByText("Hello from DeerFlow!")).toBeVisible({
      timeout: 10_000,
    });
    expect(uploadCalled).toBe(false);
  });

  test("keeps valid attachments in order when the total limit is exceeded", async ({
    page,
  }) => {
    await page.route("**/api/threads/*/uploads/limits", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          max_files: 3,
          max_file_size: 10,
          max_total_size: 5,
        }),
      }),
    );

    await page.goto("/workspace/chats/new");
    const addAttachments = page.getByTestId("add-attachments-button");
    await addAttachments.hover();
    await expect(page.getByRole("tooltip")).toContainText("5 B");

    await page.getByLabel("Upload files").setInputFiles([
      {
        name: "first.txt",
        mimeType: "text/plain",
        buffer: Buffer.from("1234"),
      },
      {
        name: "over-total.txt",
        mimeType: "text/plain",
        buffer: Buffer.from("12"),
      },
      {
        name: "second.txt",
        mimeType: "text/plain",
        buffer: Buffer.from("1"),
      },
    ]);

    const promptForm = page.locator("form").filter({
      has: page.locator('textarea[name="message"]'),
    });
    await expect(promptForm.getByText("first.txt")).toBeVisible();
    await expect(promptForm.getByText("second.txt")).toBeVisible();
    await expect(promptForm.getByText("over-total.txt")).toBeHidden();
    await expect(
      page.locator("[data-sonner-toast]").filter({ hasText: "5 B" }),
    ).toBeVisible();
  });

  test("keeps attachments visible while upload submit is pending", async ({
    page,
  }) => {
    let releaseUpload!: () => void;
    const uploadCanFinish = new Promise<void>((resolve) => {
      releaseUpload = resolve;
    });
    let uploadStarted!: () => void;
    const uploadStartedPromise = new Promise<void>((resolve) => {
      uploadStarted = resolve;
    });

    await page.route("**/api/threads/*/uploads", async (route) => {
      uploadStarted();
      await uploadCanFinish;
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          success: true,
          message: "Uploaded",
          files: [
            {
              filename: "report.docx",
              size: 12,
              path: "report.docx",
              virtual_path: "/mnt/user-data/uploads/report.docx",
              artifact_url: "/api/threads/test/uploads/report.docx",
              extension: ".docx",
            },
          ],
        }),
      });
    });

    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });
    const promptForm = page.locator("form").filter({ has: textarea });

    await page.getByLabel("Upload files").setInputFiles({
      name: "report.docx",
      mimeType:
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
      buffer: Buffer.from("fake docx"),
    });
    await expect(promptForm.getByText("report.docx")).toBeVisible();

    await textarea.fill("Summarize this document");
    await textarea.press("Enter");

    await uploadStartedPromise;
    await expect(promptForm.getByText("report.docx")).toBeVisible();

    releaseUpload();
    await expect(page.getByText("Hello from DeerFlow!")).toBeVisible({
      timeout: 10_000,
    });
    await expect(promptForm.getByText("report.docx")).toBeHidden();
  });

  test("does not fetch follow-up suggestions when disabled in config", async ({
    page,
  }) => {
    await page.route("**/api/suggestions/config", (route) => {
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ enabled: false }),
      });
    });

    let suggestionsFetched = false;
    await page.route("**/api/threads/*/suggestions", (route) => {
      suggestionsFetched = true;
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ suggestions: [] }),
      });
    });

    let streamCalled = false;
    await page.route("**/runs/stream", (route) => {
      streamCalled = true;
      return handleRunStream(route);
    });

    await page.goto("/workspace/chats/new");

    const textarea = page.getByPlaceholder(/how can i assist you/i);
    await expect(textarea).toBeVisible({ timeout: 15_000 });

    await textarea.fill("Hello");
    await textarea.press("Enter");

    await expect.poll(() => streamCalled, { timeout: 10_000 }).toBeTruthy();
    await expect(page.getByText("Hello from DeerFlow!")).toBeVisible({
      timeout: 10_000,
    });
    await page.waitForTimeout(1000);
    expect(suggestionsFetched).toBe(false);
  });
});
