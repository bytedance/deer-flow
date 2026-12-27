import { expect, test, type Page } from "@playwright/test";

import {
  handleRunStream,
  mockLangGraphAPI,
  MOCK_THREAD_ID,
  MOCK_THREAD_ID_2,
} from "./utils/mock-api";

async function submitAndReadContext(page: Page) {
  await page.route("**/api/langgraph/threads/*/runs/stream", (route) =>
    handleRunStream(route),
  );
  const submitted = page.waitForRequest(
    (req) => req.method() === "POST" && req.url().endsWith("/runs/stream"),
  );
  await page.getByRole("button", { name: "Send", exact: true }).click();
  return (await submitted).postDataJSON().context as Record<string, unknown>;
}

async function chooseEffort(page: Page, label: RegExp) {
  await page.getByRole("button", { name: /^Reasoning Effort:/ }).click();
  await page.getByRole("menuitem").filter({ hasText: label }).click();
  await page.keyboard.press("Escape");
}

for (const agent of [false, true]) {
  for (const field of ["effort", "mode"] as const) {
    const removeModel = !agent && field === "effort";
    const name = removeModel
      ? "catalog removal drops the old chat effort after another chat selects Medium"
      : `${agent ? "agent" : "normal"} thread ${field} selection preserves the account model`;
    test(name, async ({ page }) => {
      mockLangGraphAPI(page, {
        agents: [
          {
            name: "researcher",
            description: "Research agent",
            reasoning_effort: "low",
          },
        ],
        threads: [MOCK_THREAD_ID, MOCK_THREAD_ID_2].map((thread_id) => ({
          thread_id,
          agent_name: agent ? "researcher" : undefined,
        })),
      });
      await page.addInitScript(
        ({ threadId }) => {
          const key = `deerflow.thread-model.${threadId}`;
          if (localStorage.getItem(key) === null)
            localStorage.setItem(key, "thread-model");
        },
        { threadId: MOCK_THREAD_ID },
      );
      let threadModelAvailable = true;
      await page.route("**/api/models", (route) =>
        route.fulfill({
          json: {
            models: [
              {
                name: "account-model",
                display_name: "Account Model",
                supports_thinking: true,
                supports_reasoning_effort: true,
              },
              {
                name: "thread-model",
                display_name: "Thread Model",
                supports_thinking: true,
                supports_reasoning_effort: true,
                reasoning: {
                  thinking: "optional",
                  source: "contract",
                  history: null,
                  effort: {
                    values: ["low", "medium", "high", "max"],
                    default: "medium",
                    aliases: {},
                  },
                },
              },
            ].filter(
              (model) => threadModelAvailable || model.name === "account-model",
            ),
          },
        }),
      );
      await page.route("**/api/v1/auth/me", (route) =>
        route.fulfill({
          json: {
            id: "00000000-0000-0000-0000-000000000028",
            email: "thread@example.com",
            system_role: "admin",
            needs_setup: false,
          },
        }),
      );
      const patches: unknown[] = [];
      let reads = 0;
      let server = {
        model_name: "account-model",
        mode: "pro",
        reasoning_effort: "medium",
        notification_enabled: true,
        // The account already has the UI language, so only the edits below are sent.
        locale: "en-US",
      };
      await page.route("**/api/v1/auth/preferences", async (route) => {
        if (route.request().method() === "PATCH") {
          const patch = route.request().postDataJSON() as Partial<
            typeof server
          >;
          patches.push(patch);
          server = { ...server, ...patch };
          await route.fulfill({ status: 204 });
        } else {
          reads++;
          await route.fulfill({ json: server });
        }
      });
      const openChat = async (id: string) => {
        const previousReads = reads;
        await page.goto(
          `/workspace/${agent ? "agents/researcher/chats" : "chats"}/${id}`,
        );
        // Activate the mocked account and wait for its current preferences.
        await page
          .locator("[data-sidebar='sidebar']")
          .getByRole("button", { name: /Settings and more/ })
          .click();
        await page.keyboard.press("Escape");
        await page.evaluate(() =>
          document.dispatchEvent(new Event("visibilitychange")),
        );
        await expect.poll(() => reads).toBeGreaterThan(previousReads);
      };
      await openChat(MOCK_THREAD_ID);
      await expect(
        page.getByRole("button", { name: "Thread Model", exact: true }),
      ).toBeVisible();
      await expect(
        page.getByRole("button", {
          name: agent ? "Reasoning Effort: Low" : "Reasoning Effort: Medium",
          exact: true,
        }),
      ).toBeVisible();
      if (field === "effort") {
        await chooseEffort(page, removeModel ? /^Max/ : /^High/);
      } else {
        await page.getByRole("button", { name: "Pro", exact: true }).click();
        await page
          .getByRole("menuitem")
          .filter({ hasText: /^Ultra/ })
          .click();
      }
      await expect
        .poll(() => patches)
        .toEqual([
          field === "effort"
            ? { reasoning_effort: removeModel ? "max" : "high" }
            : { mode: "ultra", reasoning_effort: "high" },
        ]);
      expect(server.model_name).toBe("account-model");
      await page.keyboard.press("Escape");
      await expect(
        page.getByRole("button", { name: "Thread Model", exact: true }),
      ).toBeVisible();
      if (agent || removeModel) {
        if (field === "mode") {
          // The account saved high for Ultra, but the agent's own default is low.
          await chooseEffort(page, /^High/);
        }
        if (field === "mode" || removeModel) {
          await openChat(MOCK_THREAD_ID_2);
          await chooseEffort(page, /^Medium/);
          await expect.poll(() => server.reasoning_effort).toBe("medium");
          await openChat(MOCK_THREAD_ID);
        }
        if (removeModel) {
          await expect(
            page.getByRole("button", { name: "Reasoning Effort: Max" }),
          ).toBeVisible();
          threadModelAvailable = false;
          await openChat(MOCK_THREAD_ID);
          await expect(
            page.getByRole("button", { name: "Account Model", exact: true }),
          ).toBeVisible();
        }
        await expect(
          page.getByRole("button", {
            name: removeModel
              ? "Reasoning Effort: Medium"
              : "Reasoning Effort: High",
          }),
        ).toBeVisible();
        await page
          .getByPlaceholder(/how can i assist you/i)
          .fill("Check this task");
        expect(await submitAndReadContext(page)).toMatchObject({
          model_name: removeModel ? "account-model" : "thread-model",
          reasoning_effort: removeModel ? "medium" : "high",
          mode_default_fields: removeModel
            ? ["thinking_enabled", "reasoning_effort"]
            : ["thinking_enabled"],
          subagent_enabled: field === "mode",
        });
      }
    });
  }
}

type AgentModelOptions = {
  agentModel?: string | null;
  hasRetiredThreadModel?: boolean;
};

async function openModelSyncChat(
  page: Page,
  path: string,
  {
    agentModel = "agent-model",
    hasRetiredThreadModel = false,
    catalog = "available",
    browserOnly = false,
    agentThinking,
    accountMode,
  }: AgentModelOptions & {
    catalog?: "available" | "empty" | "unavailable";
    browserOnly?: boolean;
    agentThinking?: "required" | "unsupported";
    accountMode?: "flash" | "ultra";
  } = {},
) {
  mockLangGraphAPI(page, {
    agents: [{ name: "researcher", description: "Research agent" }],
    threads: [
      {
        thread_id: MOCK_THREAD_ID,
        agent_name: "researcher",
        title: "Research",
      },
      { thread_id: MOCK_THREAD_ID_2, title: "Regular chat" },
    ],
  });
  if (hasRetiredThreadModel) {
    await page.addInitScript((threadId) => {
      localStorage.setItem(
        `deerflow.thread-model.${threadId}`,
        "retired-model",
      );
    }, path.split("/").at(-1));
  }
  const patches: unknown[] = [];
  let reads = 0;
  let allowAgent!: () => void;
  const agentReady = new Promise<void>((resolve) => {
    allowAgent = resolve;
  });
  let allowModels!: () => void;
  const modelsReady = new Promise<void>((resolve) => {
    allowModels = resolve;
  });
  await page.route("**/api/agents/researcher", async (route) => {
    await agentReady;
    await route.fulfill({
      json: {
        name: "researcher",
        description: "Research agent",
        model: agentModel,
        reasoning_effort: "low",
        system_prompt: "Research",
        tools: [],
        skills: [],
      },
    });
  });
  await page.route("**/api/models", async (route) => {
    // Do not let the auth-disabled fixture select a model before the account
    // is activated. The real agent page must then choose its configured model.
    await modelsReady;
    if (catalog === "empty") return route.fulfill({ json: { models: [] } });
    if (catalog === "unavailable") return route.fulfill({ status: 503 });
    await route.fulfill({
      json: {
        models: [
          {
            name: "first-model",
            display_name: "First Model",
            supports_thinking: true,
            supports_reasoning_effort: true,
          },
          {
            name: "agent-model",
            display_name: "Agent Model",
            supports_thinking: agentThinking !== "unsupported",
            supports_reasoning_effort: !agentThinking,
            reasoning: agentThinking && {
              thinking: agentThinking,
              effort: null,
              source: "contract",
              history: null,
            },
          },
          {
            name: "account-model",
            display_name: "Account Model",
            supports_thinking: true,
          },
        ],
      },
    });
  });
  await page.route("**/api/v1/auth/me", (route) =>
    route.fulfill({
      json: {
        id: browserOnly ? "default" : "00000000-0000-0000-0000-000000000027",
        email: "agent@example.com",
        system_role: "admin",
        needs_setup: false,
      },
    }),
  );
  await page.route("**/api/v1/auth/preferences", async (route) => {
    if (route.request().method() === "PATCH") {
      patches.push(route.request().postDataJSON());
      await route.fulfill({ status: 204 });
    } else {
      reads++;
      await route.fulfill({
        json: {
          model_name: hasRetiredThreadModel ? "account-model" : null,
          mode: accountMode ?? null,
          reasoning_effort: null,
          notification_enabled: true,
          locale: "en-US",
        },
      });
    }
  });
  await page.goto(path);
  if (!browserOnly) {
    await page
      .locator("[data-sidebar='sidebar']")
      .getByRole("button", { name: /Settings and more/ })
      .click();
    await page.keyboard.press("Escape");
    await page.evaluate(() =>
      document.dispatchEvent(new Event("visibilitychange")),
    );
    await expect.poll(() => reads).toBe(1);
  }
  return { allowAgent, allowModels, patches, reads: () => reads };
}

async function openAgentChat(
  page: Page,
  first: "agent" | "models",
  { agentModel, hasRetiredThreadModel }: AgentModelOptions = {},
) {
  const threadId = hasRetiredThreadModel ? MOCK_THREAD_ID : "new";
  const { allowAgent, allowModels, patches, reads } = await openModelSyncChat(
    page,
    `/workspace/agents/researcher/chats/${threadId}`,
    { agentModel, hasRetiredThreadModel },
  );
  // Wait for the first result to render in the signed-in workspace before
  // releasing the second. A response alone can belong to the previous mount.
  if (hasRetiredThreadModel) {
    allowAgent();
    allowModels();
  } else if (first === "agent") {
    allowAgent();
    await expect(
      page.getByText("Research agent", { exact: true }),
    ).toBeVisible();
    if (agentModel === null) {
      const input = page.getByPlaceholder(/how can i assist you/i);
      await input.fill("Check this task");
      await expect(
        page.getByRole("button", { name: "Send", exact: true }),
      ).toBeDisabled();
      await input.press("Enter");
    }
    allowModels();
  } else {
    allowModels();
    await expect(
      page.getByRole("button", { name: "Send", exact: true }),
    ).toBeDisabled();
    await page
      .getByRole("button", { name: "Choose a model", exact: true })
      .click();
    await expect(
      page.getByRole("button", {
        name: "First Model (first-model)",
        exact: true,
      }),
    ).toBeVisible();
    await page.keyboard.press("Escape");
    const input = page.getByPlaceholder(/how can i assist you/i);
    await input.fill("Check this task");
    await input.press("Enter");
    allowAgent();
  }
  const pickerName = hasRetiredThreadModel
    ? "Account Model"
    : agentModel === null
      ? "First Model"
      : "Agent Model";
  const picker = page.getByRole("button", { name: pickerName, exact: true });
  await expect(picker).toBeVisible();
  // Flush the local outbox cycle through a completed server read, so this also
  // catches a PATCH that would otherwise arrive just after the UI assertion.
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect.poll(reads).toBe(2);
  expect(patches).toEqual([]);
  return { picker, patches };
}

test("custom agent automatic default does not become an account preference", async ({
  page,
}) => {
  const { picker, patches } = await openAgentChat(page, "agent");
  // Explicit model selections on this same page must still be synchronized.
  await picker.click();
  await page
    .getByRole("button", { name: "First Model (first-model)", exact: true })
    .click();
  await expect.poll(() => patches).toEqual([{ model_name: "first-model" }]);
});

test("custom agent uses its default for the first run when models load first", async ({
  page,
}) => {
  const { patches } = await openAgentChat(page, "models");
  await expect(page.getByPlaceholder(/how can i assist you/i)).toHaveValue(
    "Check this task",
  );
  expect(await submitAndReadContext(page)).toMatchObject({
    agent_name: "researcher",
    model_name: "agent-model",
  });
  expect(patches).toEqual([]);
});

test("custom agent without a default waits for the model catalog before sending", async ({
  page,
}) => {
  const { patches } = await openAgentChat(page, "agent", { agentModel: null });
  await expect(page.getByPlaceholder(/how can i assist you/i)).toHaveValue(
    "Check this task",
  );
  expect(await submitAndReadContext(page)).toMatchObject({
    agent_name: "researcher",
    model_name: "first-model",
  });
  expect(patches).toEqual([]);
});

test("custom agent uses the account model after a thread model retires", async ({
  page,
}) => {
  const { patches } = await openAgentChat(page, "models", {
    hasRetiredThreadModel: true,
  });
  await page.getByPlaceholder(/how can i assist you/i).fill("Check this task");
  expect(await submitAndReadContext(page)).toMatchObject({
    agent_name: "researcher",
    model_name: "account-model",
  });
  expect(patches).toEqual([]);
});

test("regular chat uses the account model after a thread model retires", async ({
  page,
}) => {
  const { allowModels, patches } = await openModelSyncChat(
    page,
    `/workspace/chats/${MOCK_THREAD_ID_2}`,
    { hasRetiredThreadModel: true },
  );
  allowModels();
  await expect(
    page.getByRole("button", { name: "Account Model", exact: true }),
  ).toBeVisible();
  await page
    .getByPlaceholder(/how can i assist you/i)
    .fill("Continue the chat");
  expect(await submitAndReadContext(page)).toMatchObject({
    model_name: "account-model",
  });
  expect(patches).toEqual([]);
});

for (const source of ["account", "browser", "browser selection"] as const) {
  test(`custom agent uses only saved choices after navigation (${source})`, async ({
    page,
  }) => {
    const browserOnly = source !== "account";
    const explicit = source === "browser selection";
    const { allowAgent, allowModels, patches } = await openModelSyncChat(
      page,
      "/workspace/chats/new",
      { browserOnly },
    );
    allowModels();
    const first = page.getByRole("button", {
      name: "First Model",
      exact: true,
    });
    await expect(first).toBeVisible();
    if (explicit) {
      await first.click();
      await page
        .getByRole("button", {
          name: "Account Model (account-model)",
          exact: true,
        })
        .click();
      await expect(
        page.getByRole("button", { name: "Account Model", exact: true }),
      ).toBeVisible();
    }
    await page
      .locator("[data-sidebar='sidebar'] a[href='/workspace/agents']")
      .click();
    await page.getByRole("button", { name: "Chat", exact: true }).click();
    await page.waitForURL("**/workspace/agents/researcher/chats/new");
    if (!explicit)
      await expect(
        page.getByRole("button", { name: "Send", exact: true }),
      ).toBeDisabled();
    allowAgent();
    await expect(
      page.getByText("Research agent", { exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", {
        name: explicit ? "Account Model" : "Agent Model",
        exact: true,
      }),
    ).toBeVisible();
    await page
      .getByPlaceholder(/how can i assist you/i)
      .fill("Check this task");
    expect(await submitAndReadContext(page)).toMatchObject({
      agent_name: "researcher",
      model_name: explicit ? "account-model" : "agent-model",
    });
    expect(patches).toEqual([]);
    if (browserOnly) {
      const saved = await page.evaluate(() => {
        const settings = JSON.parse(
          localStorage.getItem("deerflow.local-settings") ?? "{}",
        ) as { context?: { model_name?: string } };
        return settings.context?.model_name;
      });
      expect(saved).toBe(explicit ? "account-model" : undefined);
    }
  });
}

for (const returning of [false, true]) {
  test(`regular chat uses its own model after leaving an Agent (${returning ? "return" : "first visit"})`, async ({
    page,
  }) => {
    const regularPath = `/workspace/chats/${MOCK_THREAD_ID_2}`;
    const agentPath = `/workspace/agents/researcher/chats/${MOCK_THREAD_ID}`;
    const { allowAgent, allowModels } = await openModelSyncChat(
      page,
      returning ? regularPath : agentPath,
      { browserOnly: true },
    );
    allowModels();
    allowAgent();
    const sidebar = page.locator("[data-sidebar='sidebar']");
    const regularModel = page.getByRole("button", {
      name: "First Model",
      exact: true,
    });
    if (returning) {
      await expect(regularModel).toBeVisible();
      await chooseEffort(page, /^High/);
      await expect(
        page.getByRole("button", { name: "Reasoning Effort: High" }),
      ).toBeVisible();
      await sidebar.locator(`a[href='${agentPath}']`).click();
    }
    await expect(
      page.getByRole("button", { name: "Agent Model", exact: true }),
    ).toBeVisible();
    await chooseEffort(page, /^Medium/);
    await expect(
      page.getByRole("button", { name: "Reasoning Effort: Medium" }),
    ).toBeVisible();

    // A full page load would discard the previous chat's in-memory model.
    await sidebar.locator(`a[href='${regularPath}']`).click();
    await page.waitForURL(regularPath);
    await expect(regularModel).toBeVisible();
    if (returning) {
      await expect(
        page.getByRole("button", { name: "Reasoning Effort: High" }),
      ).toBeVisible();
    }
    await page
      .getByPlaceholder(/how can i assist you/i)
      .fill("Continue the chat");
    const context = await submitAndReadContext(page);
    expect(context).toMatchObject({
      model_name: "first-model",
      reasoning_effort: returning ? "high" : "medium",
      mode_default_fields: returning
        ? ["thinking_enabled"]
        : ["thinking_enabled", "reasoning_effort"],
    });
  });
}

for (const [preferred, thinking, temporary] of [
  ["Ultra", "unsupported", "Flash"],
  ["Flash", "required", "Reasoning"],
] as const) {
  test(`restores ${preferred} after an Agent temporarily requires ${temporary}`, async ({
    page,
  }) => {
    const regularPath = `/workspace/chats/${MOCK_THREAD_ID_2}`;
    const agentPath = `/workspace/agents/researcher/chats/${MOCK_THREAD_ID}`;
    const ultra = preferred === "Ultra";
    // Use a browser-local selection in one direction and a saved account
    // preference in the other. Neither automatic switch should edit the account.
    const { allowAgent, allowModels, patches } = await openModelSyncChat(
      page,
      regularPath,
      {
        browserOnly: ultra,
        accountMode: ultra ? undefined : "flash",
        agentThinking: thinking,
      },
    );
    allowModels();
    allowAgent();
    const sidebar = page.locator("[data-sidebar='sidebar']");
    const button = (name: string) =>
      page.getByRole("button", { name, exact: true });
    await expect(button("First Model")).toBeVisible();
    if (ultra) {
      await button("Pro").click();
      await page
        .getByRole("menuitem")
        .filter({ hasText: /^Ultra/ })
        .click();
      await page.keyboard.press("Escape");
    }
    await expect(button(preferred)).toBeVisible();
    const timeOrigin = await page.evaluate(() => performance.timeOrigin);
    await sidebar.locator(`a[href='${agentPath}']`).click();
    await expect(button("Agent Model")).toBeVisible();
    await expect(button(temporary)).toBeVisible();
    await sidebar.locator(`a[href='${regularPath}']`).click();
    await expect(button("First Model")).toBeVisible();
    expect(await page.evaluate(() => performance.timeOrigin)).toBe(timeOrigin);
    await page
      .getByPlaceholder(/how can i assist you/i)
      .fill("Continue the task");
    await expect.soft(button(preferred)).toBeVisible();
    expect(await submitAndReadContext(page)).toMatchObject({
      model_name: "first-model",
      mode: ultra ? "ultra" : "flash",
      thinking_enabled: ultra,
      is_plan_mode: ultra,
      subagent_enabled: ultra,
    });
    expect(patches).toEqual([]);
  });
}

test("agent effort survives a different model in a regular chat", async ({
  page,
}) => {
  const agentPath = `/workspace/agents/researcher/chats/${MOCK_THREAD_ID}`;
  const { allowAgent, allowModels } = await openModelSyncChat(page, agentPath, {
    browserOnly: true,
  });
  allowModels();
  allowAgent();
  const sidebar = page.locator("[data-sidebar='sidebar']");
  const agentModel = page.getByRole("button", {
    name: "Agent Model",
    exact: true,
  });
  await expect(agentModel).toBeVisible();
  await chooseEffort(page, /^High/);
  await expect(
    page.getByRole("button", { name: "Reasoning Effort: High" }),
  ).toBeVisible();

  await page.goto(`/workspace/chats/${MOCK_THREAD_ID_2}`);
  await expect(
    page.getByRole("button", { name: "First Model", exact: true }),
  ).toBeVisible();
  await chooseEffort(page, /^Medium/);
  await expect(
    page.getByRole("button", { name: "Reasoning Effort: Medium" }),
  ).toBeVisible();

  await sidebar.locator(`a[href='${agentPath}']`).click();
  await expect(agentModel).toBeVisible();
  await page
    .getByPlaceholder(/how can i assist you/i)
    .fill("Continue research");
  await expect
    .soft(page.getByRole("button", { name: "Reasoning Effort: High" }))
    .toBeVisible();
  expect(await submitAndReadContext(page)).toMatchObject({
    model_name: "agent-model",
    reasoning_effort: "high",
    mode_default_fields: ["thinking_enabled"],
  });
});

for (const catalog of ["empty", "unavailable"] as const) {
  test(`custom agent keeps the draft when the model catalog is ${catalog}`, async ({
    page,
  }) => {
    const runs: unknown[] = [];
    const goalWrites: string[] = [];
    page.on("request", (request) => {
      if (request.method() === "PUT" && request.url().endsWith("/goal")) {
        goalWrites.push(request.url());
      }
      if (
        request.method() === "POST" &&
        request.url().endsWith("/runs/stream")
      ) {
        runs.push(request.postDataJSON());
      }
    });
    const { allowModels, allowAgent, reads } = await openModelSyncChat(
      page,
      `/workspace/agents/researcher/chats/${MOCK_THREAD_ID}`,
      { hasRetiredThreadModel: true, catalog },
    );
    const response = page.waitForResponse("**/api/models");
    allowModels();
    await response;
    allowAgent();
    if (catalog === "unavailable") {
      // The banner appears only after the model query exhausts its retry.
      await expect(page.getByText(/Models couldn't be loaded/)).toBeVisible();
    }
    const input = page.getByPlaceholder(/how can i assist you/i);
    await page.route("**/api/threads/*/compact", (route) =>
      route.fulfill({ json: { compacted: true } }),
    );
    const send = page.getByRole("button", { name: "Send", exact: true });
    for (const [command, method, endpoint] of [
      ["/goal ", "GET", "goal"],
      ["/goal clear", "DELETE", "goal"],
      ["/context compact", "POST", "compact"],
    ] as const) {
      await input.fill(command);
      await expect(send).toBeEnabled();
      const request = page.waitForRequest(
        (req) =>
          req.method() === method &&
          req.url().endsWith(`/threads/${MOCK_THREAD_ID}/${endpoint}`),
      );
      await input.press("Enter");
      await request;
      await expect(input).toHaveValue("");
    }
    await input.fill("/goal Start a new run");
    await expect(send).toBeDisabled();
    await input.press("Enter");
    await expect(input).toHaveValue("/goal Start a new run");
    await input.fill("Keep this draft");
    await input.press("Enter");
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect.poll(reads).toBe(2);
    expect(runs).toEqual([]);
    expect(goalWrites).toEqual([]);
    await expect(input).toHaveValue("Keep this draft");
    await expect(send).toBeDisabled();
    if (catalog === "unavailable") {
      await page.route("**/api/models", (route) =>
        route.fulfill({
          json: {
            models: [{ name: "account-model", display_name: "Account Model" }],
          },
        }),
      );
      await page.getByRole("button", { name: "Retry", exact: true }).click();
      await expect(input).toHaveValue("Keep this draft");
      expect(await submitAndReadContext(page)).toMatchObject({
        model_name: "account-model",
      });
      expect(runs).toHaveLength(1);
    }
  });
}

test("automatic model fallback cannot overwrite a slowly loaded account preference", async ({
  page,
}) => {
  mockLangGraphAPI(page);
  const patches: unknown[] = [];
  let requested = false;
  let release!: () => void;
  const delayed = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route("**/api/models", (route) =>
    route.fulfill({
      json: {
        models: [
          { name: "model-a", display_name: "Model A", supports_thinking: true },
          { name: "model-b", display_name: "Model B", supports_thinking: true },
        ],
      },
    }),
  );
  await page.route("**/api/v1/auth/me", (route) =>
    route.fulfill({
      json: {
        id: "00000000-0000-0000-0000-000000000026",
        email: "model@example.com",
        system_role: "admin",
        needs_setup: false,
      },
    }),
  );
  await page.route("**/api/v1/auth/preferences", async (route) => {
    if (route.request().method() === "PATCH") {
      patches.push(route.request().postDataJSON());
      await route.fulfill({ status: 204 });
      return;
    }
    requested = true;
    await delayed;
    await route.fulfill({
      json: {
        model_name: "model-b",
        mode: "pro",
        reasoning_effort: "high",
        notification_enabled: true,
        locale: "en-US",
      },
    });
  });
  await page.goto("/workspace/chats/new");
  // Wait for actual hydration before refreshing the auth-disabled fixture's
  // AuthProvider into a session account with a deliberately slow preference GET.
  await page
    .locator("[data-sidebar='sidebar']")
    .getByRole("button", { name: /Settings and more/ })
    .click();
  await page.keyboard.press("Escape");
  await page.evaluate(() =>
    document.dispatchEvent(new Event("visibilitychange")),
  );
  await expect.poll(() => requested).toBe(true);
  await expect(
    page.getByRole("button", { name: "Model A", exact: true }),
  ).toBeVisible();
  release();
  await expect(
    page.getByRole("button", { name: "Model B", exact: true }),
  ).toBeVisible();
  expect(patches).toEqual([]);
});
