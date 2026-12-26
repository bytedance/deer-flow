import { mkdir } from "node:fs/promises";
import path from "node:path";

import { expect, test, type Page } from "@playwright/test";

import { mockLangGraphAPI } from "./utils/mock-api";

const skills = [
  {
    name: "deep-research",
    description:
      "Search, cross-check sources, and write a detailed research report.",
  },
  {
    name: "data-analysis",
    description: "Analyze structured data and create charts.",
  },
  {
    name: "academic-paper-review",
    description:
      "Review research papers, methods, contributions, and limitations.",
  },
  {
    name: "ppt-generation",
    description: "Create presentations from ideas and reference materials.",
  },
  {
    name: "frontend-design",
    description: "Build polished frontend interfaces.",
  },
  {
    name: "image-generation",
    description: "Generate images from a written description.",
  },
  {
    name: "podcast-generation",
    description: "Create podcast scripts and audio.",
  },
  {
    name: "skill-creator",
    description: "Create reusable skills for new tasks.",
  },
  {
    name: "skill-reviewer",
    description: "Review skill quality and report potential issues.",
  },
].map((skill) => ({
  ...skill,
  category: "public",
  enabled: true,
  license: "MIT",
}));

async function mockCatalog(page: Page, locale = "en-US") {
  mockLangGraphAPI(page, { skills, threads: [] });
  await page.route("**/api/mcp/personal/config", (route) =>
    route.fulfill({
      json: {
        mcp_servers: {
          GitHub: {
            capability: {
              id: "fixture-github",
              plugin_id: "github",
              version: "1",
            },
            description:
              locale === "zh-CN"
                ? "搜索代码与仓库，查看 Issue 和 Pull Request，协助推进开发工作。"
                : "Search code and repositories, review issues, and work with pull requests.",
            enabled: true,
            type: "http",
            url: "https://example.test/github",
          },
          Notion: {
            capability: {
              id: "fixture-notion",
              plugin_id: "notion",
              version: "1",
            },
            description:
              locale === "zh-CN"
                ? "搜索工作空间里的笔记和文档，整理资料，创建新的页面。"
                : "Search workspace notes and documents, organize knowledge, and create pages.",
            enabled: true,
            type: "http",
            url: "https://example.test/notion",
          },
          "Brave Search": {
            capability: {
              id: "fixture-brave-search",
              plugin_id: "brave-search",
              version: "1",
            },
            description:
              locale === "zh-CN"
                ? "搜索互联网上的信息，为研究、写作和决策补充最新资料。"
                : "Search the web for information to support research, writing, and decisions.",
            enabled: true,
            command: "example-search",
          },
          Filesystem: {
            capability: {
              id: "fixture-filesystem",
              plugin_id: "filesystem",
              version: "1",
            },
            description:
              locale === "zh-CN"
                ? "访问已授权的文件夹，读取文件内容并整理本地工作资料。"
                : "Access authorized folders, read files, and organize local working documents.",
            enabled: true,
            command: "example-files",
          },
          PostgreSQL: {
            capability: {
              id: "fixture-postgres",
              plugin_id: "database",
              version: "1",
            },
            description:
              locale === "zh-CN"
                ? "查询数据库中的业务数据，探索表结构，辅助数据分析。"
                : "Query business data, explore database schemas, and support analysis.",
            enabled: false,
            command: "example-database",
          },
        },
      },
    }),
  );
}

async function screenshot(page: Page, name: string) {
  const directory = process.env.CAPABILITY_SCREENSHOT_DIR;
  if (!directory) return;
  await mkdir(directory, { recursive: true });
  await page.screenshot({ path: path.join(directory, name), fullPage: true });
}

test("catalog navigation, search, details, and migrated settings", async ({
  page,
  baseURL,
}) => {
  test.setTimeout(90_000);
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.setViewportSize({ width: 1512, height: 1060 });
  await page
    .context()
    .addCookies([{ name: "locale", value: "zh-CN", url: baseURL! }]);
  await mockCatalog(page, "zh-CN");
  await page.goto("/workspace/capabilities");
  await expect(
    page.getByRole("heading", { name: "能力中心", exact: true }),
  ).toBeVisible();
  await expect(page.locator("article")).toHaveCount(19);
  await expect(page.locator("a[href='/workspace/capabilities']")).toBeVisible();
  await screenshot(page, "capability-center-plugins.png");

  await page
    .getByRole("textbox", { name: "搜索插件名称或用途" })
    .fill("Notion");
  await expect(page.locator("article")).toHaveCount(1);
  await page
    .getByRole("button", { name: "编辑 Notion (我的插件)", exact: true })
    .click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await expect(
    page.getByRole("textbox", { name: "MCP 服务器 JSON 定义" }),
  ).toHaveValue(/example.test\/notion/);
  await page.keyboard.press("Escape");
  await page.getByRole("tab", { name: "技能", exact: true }).click();
  await expect(page.locator("article")).toHaveCount(9);
  await expect(
    page.getByRole("button", { name: "查看详情 深度研究", exact: true }),
  ).toBeVisible();
  await page.setViewportSize({ width: 1512, height: 1270 });
  await screenshot(page, "capability-center-skills.png");
  await page
    .getByRole("button", { name: "查看详情 深度研究", exact: true })
    .click();
  await expect(
    page.getByRole("dialog").getByText(skills[0]!.description),
  ).toBeVisible();
  await page.keyboard.press("Escape");
  await page.getByRole("tab", { name: "社区", exact: true }).click();
  await expect(page.getByText("从社区带来新的技能")).toBeVisible();

  await page.goto("/workspace/capabilities?settings=appearance");
  const settings = page.getByRole("dialog", { name: "设置", exact: true });
  await expect(settings).toBeVisible();
  for (const name of ["工具", "集成", "技能"]) {
    await expect(
      settings.getByRole("button", { name, exact: true }),
    ).toHaveCount(0);
  }
  expect(errors).toEqual([]);
});

test("the skills catalog fits a mobile viewport", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockCatalog(page);
  await page.goto("/workspace/capabilities?tab=skills");
  await expect(page).toHaveURL(/workspace\/capabilities\?tab=skills/);
  await expect(page.locator("article")).toHaveCount(9);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page
    .getByRole("button", { name: "Toggle Sidebar", exact: true })
    .click();
  await expect(
    page.getByRole("link", { name: "Capability Center" }),
  ).toBeVisible();
});

test("MCP access errors preserve the independently available Lark integration", async ({
  page,
}) => {
  await mockCatalog(page);
  await page.route("**/api/mcp/personal/config", (route) =>
    route.fulfill({ status: 403, json: { detail: "Admin only" } }),
  );
  await page.goto("/workspace/capabilities");
  await expect(
    page.getByRole("alert").filter({ hasText: "Admin privileges" }),
  ).toBeVisible();
  await expect(
    page.locator("article").filter({ hasText: "Lark / Feishu" }),
  ).toBeVisible();
  await expect(
    page
      .getByRole("region", { name: "My plugins", exact: true })
      .getByRole("button", { name: "Add MCP plugin (My plugins)" }),
  ).toHaveCount(0);
});

test("Community search gives feedback and clearing it restores import guidance", async ({
  page,
}) => {
  await mockCatalog(page);
  await page.goto("/workspace/capabilities?tab=skills");
  await expect(page.locator("article")).toHaveCount(9);
  const search = page.getByRole("textbox", {
    name: "Search skills by name or purpose",
  });
  await search.fill("nonexistent-query");
  await expect(
    page.getByText("No matches found", { exact: true }),
  ).toBeVisible();
  await page.getByRole("tab", { name: "Community", exact: true }).click();
  await expect(search).toHaveValue("nonexistent-query");
  await expect(
    page.getByText("No matches found", { exact: true }),
  ).toBeVisible();
  await expect(
    page.getByText("Bring a skill from the community", { exact: true }),
  ).toHaveCount(0);
  await search.fill("   ");
  await expect(
    page.getByText("Bring a skill from the community", { exact: true }),
  ).toBeVisible();
  await search.fill("");
  await page.getByRole("tab", { name: "Built-in", exact: true }).click();
  await expect(page.locator("article")).toHaveCount(9);
});

test("plugin filters remain usable after an MCP refetch fails", async ({
  page,
}) => {
  await mockCatalog(page);
  let failRead = false;
  await page.route("**/api/mcp/personal/config", async (route) => {
    if (route.request().method() === "PATCH") {
      failRead = true;
      return route.fulfill({ json: { mcp_servers: {} } });
    }
    if (failRead)
      return route.fulfill({ status: 403, json: { detail: "Admin only" } });
    return route.fallback();
  });
  await page.goto("/workspace/capabilities");
  await expect(page.locator("article")).toHaveCount(19);
  const installed = page.getByRole("tab", { name: "Installed", exact: true });
  await installed.click();
  await expect(page.locator("article")).toHaveCount(5);
  await page
    .getByRole("switch", { name: "Enabled GitHub (My plugins)", exact: true })
    .click();
  await expect(
    page.getByRole("alert").filter({ hasText: "Admin privileges" }),
  ).toBeVisible();
  await expect(installed).toHaveAttribute("aria-selected", "true");
  await expect(
    page
      .getByRole("region", { name: "My plugins", exact: true })
      .getByRole("button", { name: "Add MCP plugin (My plugins)" }),
  ).toHaveCount(0);
  await page.getByRole("tab", { name: "All plugins", exact: true }).click();
  await expect(
    page.locator("article").filter({ hasText: "Lark / Feishu" }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Configure Lark / Feishu", exact: true })
    .click();
  await expect(page.getByRole("dialog")).toBeVisible();
});

test("plugin categories, setup guides, and installed state remain distinct", async ({
  page,
  baseURL,
}) => {
  await page.setViewportSize({ width: 1512, height: 1700 });
  await page
    .context()
    .addCookies([{ name: "locale", value: "zh-CN", url: baseURL! }]);
  await mockCatalog(page, "zh-CN");
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto("/workspace/capabilities");
  await expect(page.locator("article")).toHaveCount(19);
  for (const name of [
    "办公协作",
    "文档与知识",
    "搜索与研究",
    "业务与数据",
    "研发与运维",
  ]) {
    await expect(
      page.getByRole("heading", { name, exact: true }).first(),
    ).toBeVisible();
  }
  await screenshot(page, "capability-catalog-zh.png");
  await page.getByRole("button", { name: "办公协作", exact: true }).click();
  await expect(page.locator("article")).toHaveCount(3);
  await expect(
    page.locator("article").filter({ hasText: "GitHub" }),
  ).toHaveCount(0);
  await page
    .getByRole("button", { name: "配置 企业微信群通知", exact: true })
    .click();
  await expect(page.getByRole("dialog")).toContainText("企业微信");
  await expect(page.getByRole("dialog").getByRole("link")).toHaveAttribute(
    "href",
    "https://developer.work.weixin.qq.com/document/path/91770",
  );
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "全部分类", exact: true }).click();
  await page
    .getByRole("textbox", { name: "搜索插件名称或用途" })
    .fill("firecrawl");
  await expect(page.locator("article")).toHaveCount(1);
  await expect(page.locator("article")).toContainText("推荐接入");
  await page
    .getByRole("button", { name: "接入指南 Firecrawl", exact: true })
    .click();
  await expect(page.getByRole("dialog")).toContainText("Firecrawl");
  await screenshot(page, "capability-catalog-detail-zh.png");
  await page.keyboard.press("Escape");
  await page.getByRole("tab", { name: "已安装", exact: true }).click();
  await expect(page.locator("article")).toHaveCount(0);
  await expect(
    page.getByText("没有找到匹配的内容", { exact: true }).first(),
  ).toBeVisible();
  await page.getByRole("textbox", { name: "搜索插件名称或用途" }).fill("");
  await expect(page.locator("article")).toHaveCount(5);
  await page.getByRole("tab", { name: "全部插件", exact: true }).click();
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await screenshot(page, "capability-catalog-mobile.png");
  expect(errors).toEqual([]);
});

test("English plugin catalog preview", async ({ page }) => {
  await page.setViewportSize({ width: 1512, height: 1850 });
  await mockCatalog(page);
  await page.goto("/workspace/capabilities");
  await expect(page.locator("article")).toHaveCount(19);
  await expect(
    page.locator("article").filter({ hasText: "Baizhi Cloud Browser" }),
  ).toHaveCount(1);
  await screenshot(page, "capability-catalog-en.png");
});

test("百智云云浏览器 catalog search opens the existing masked HTTP MCP form", async ({
  page,
  baseURL,
}) => {
  await page.setViewportSize({ width: 1512, height: 1060 });
  await page
    .context()
    .addCookies([{ name: "locale", value: "zh-CN", url: baseURL! }]);
  await mockCatalog(page, "zh-CN");
  let submission: Record<string, unknown> | null = null;
  await page.route("**/api/capabilities/installations", (route) => {
    submission = route.request().postDataJSON() as Record<string, unknown>;
    return route.fulfill({ json: { items: [], can_manage: true } });
  });
  await page.goto("/workspace/capabilities");
  await page
    .getByRole("textbox", { name: "搜索插件名称或用途" })
    .fill("百智云云浏览器");
  const card = page.locator("article").filter({ hasText: "百智云云浏览器" });
  await expect(card).toHaveCount(1);
  await expect(card).toContainText("百智云云浏览器");
  await expect(card).not.toContainText("CapyBrowser");
  await expect(card).toContainText("CDP 客户端");
  await screenshot(page, "deerflow-baizhi-cloud-browser-card.png");
  await card.getByRole("button", { name: "配置 百智云云浏览器" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText(
    "https://capybrowser.app.baizhi.cloud/mcp",
  );
  await expect(dialog).toContainText("只填写 Bearer <自己的 API Key>");
  await expect(dialog).not.toContainText("Authorization: Bearer");
  await expect(dialog.getByRole("link")).toHaveAttribute(
    "href",
    "https://capybrowser.app.baizhi.cloud/docs/installation.md",
  );
  await expect(
    dialog.getByLabel("授权请求头", { exact: true }),
  ).toHaveAttribute("type", "password");
  await expect(
    dialog.getByLabel("授权请求头", { exact: true }),
  ).toHaveAttribute("required", "");
  await dialog.getByLabel("连接名称").fill("baizhi-cloud-browser");
  await dialog
    .getByLabel("服务地址")
    .fill("https://capybrowser.app.baizhi.cloud/mcp");
  await dialog
    .getByLabel("授权请求头", { exact: true })
    .fill("Bearer fixture-only-capy-key");
  await page.waitForTimeout(300); // Let the dialog transition finish before the review screenshot.
  await screenshot(page, "deerflow-baizhi-cloud-browser-form.png");
  await dialog.getByRole("button", { name: "保存配置" }).click();
  await expect(dialog).toHaveCount(0);
  expect(submission).toMatchObject({
    plugin_id: "capybrowser",
    name: "baizhi-cloud-browser",
    scope: "user",
    configuration: {
      type: "http",
      url: "https://capybrowser.app.baizhi.cloud/mcp",
      headers: { Authorization: "Bearer fixture-only-capy-key" },
    },
  });
});

test("manifest installation saves through the adapter and refreshes the catalog", async ({
  page,
}) => {
  mockLangGraphAPI(page);
  let installed: Record<string, unknown> | null = null;
  let submission: Record<string, unknown> | null = null;
  await page.route("**/api/mcp/personal/config", (route) =>
    route.fulfill({
      json: { mcp_servers: installed ? { "team-code": installed } : {} },
    }),
  );
  await page.route("**/api/capabilities/installations", (route) => {
    submission = route.request().postDataJSON() as Record<string, unknown>;
    installed = {
      ...(submission.configuration as Record<string, unknown>),
      capability: { id: "stable-github", plugin_id: "github", version: "1" },
    };
    return route.fulfill({ json: { items: [], can_manage: true } });
  });
  await page.goto("/workspace/capabilities");
  await page
    .getByRole("textbox", { name: "Search plugins by name or purpose" })
    .fill("github");
  await page
    .getByRole("button", { name: "Configure GitHub", exact: true })
    .click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Connection name").fill("team-code");
  await dialog.getByLabel("Server URL").fill("https://example.test/mcp");
  await dialog
    .getByLabel("Authorization header (optional)")
    .fill("Bearer fixture-only");
  await dialog.getByRole("button", { name: "Save configuration" }).click();
  await expect(dialog).toHaveCount(0);
  expect(submission).toMatchObject({
    plugin_id: "github",
    name: "team-code",
    configuration: {
      type: "http",
      headers: { Authorization: "Bearer fixture-only" },
    },
  });
  await page
    .getByRole("textbox", { name: "Search plugins by name or purpose" })
    .fill("");
  await expect(
    page.getByRole("button", {
      name: "Edit team-code (My plugins)",
      exact: true,
    }),
  ).toBeVisible();
  await expect(
    page.locator("article").filter({ hasText: "team-code" }),
  ).toHaveCount(1);
  await page.reload();
  await expect(
    page.getByRole("button", {
      name: "Edit team-code (My plugins)",
      exact: true,
    }),
  ).toBeVisible();
});

for (const { locale, hint } of [
  { locale: "en-US", hint: "Enter an HTTP or HTTPS server URL." },
  { locale: "zh-CN", hint: "请输入 HTTP 或 HTTPS 服务地址。" },
]) {
  test(`${locale} server URL errors use the localized hint`, async ({
    page,
    baseURL,
  }) => {
    const errors: string[] = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page
      .context()
      .addCookies([{ name: "locale", value: locale, url: baseURL! }]);
    mockLangGraphAPI(page);
    let submissions = 0;
    await page.route("**/api/capabilities/installations", (route) => {
      submissions += 1;
      return route.fulfill({
        status: 422,
        json: { detail: "fixture server rejection" },
      });
    });
    const dialog = page.getByRole("dialog");
    const url = dialog.locator("#plugin-field-url");
    const save = dialog.locator("button[type=submit]");
    // The first two values do not parse as URLs; the last parses with a
    // scheme the form rejects. All three must read the same to the user. Each
    // value gets a fresh dialog, so the previous value's alert cannot match.
    for (const value of ["foo", "example.test/mcp", "ftp://example.test/mcp"]) {
      await page.goto("/workspace/capabilities?plugin=github");
      await url.fill(value);
      await save.click();
      await expect(dialog.getByRole("alert")).toHaveText(hint);
      await expect(url).toHaveValue(value);
    }
    expect(submissions).toBe(0);

    await url.fill("https://example.test/mcp");
    await save.click();
    await expect(dialog.getByRole("alert")).toHaveText(
      "fixture server rejection",
    );
    expect(submissions).toBe(1);
    expect(errors).toEqual([]);
  });
}

test("agent selection saves explicit plugin IDs and an empty skill list", async ({
  page,
}) => {
  mockLangGraphAPI(page, {
    agents: [{ name: "analyst", description: "Analyze reports" }],
    skills,
  });
  await page.route("**/api/capabilities/installations/mcp?scope=all", (route) =>
    route.fulfill({
      json: {
        can_manage: false,
        items: [
          {
            id: "stable-github",
            name: "Team GitHub",
            adapter: "mcp",
            reference: "team-code",
            installed: true,
            enabled: true,
          },
        ],
      },
    }),
  );
  let selection: Record<string, unknown> | undefined;
  await page.route("**/api/agents", (route) =>
    route.fulfill({ json: { agents: [{ name: "analyst", ...selection }] } }),
  );
  await page.route("**/api/agents/analyst", (route) => {
    if (route.request().method() === "PUT")
      selection = route.request().postDataJSON() as Record<string, unknown>;
    return route.fulfill({ json: { name: "analyst", ...selection } });
  });
  await page.goto("/workspace/agents");
  await page.getByTitle("Agent settings", { exact: true }).click();
  const dialog = page.getByRole("dialog");
  await dialog
    .locator("summary")
    .filter({ hasText: "Plugins and skills" })
    .click();
  const plugins = dialog.getByRole("group", {
    name: "MCP plugins",
    exact: true,
  });
  await plugins.getByLabel("Use all enabled", { exact: true }).uncheck();
  await plugins.getByLabel("Team GitHub", { exact: true }).check();
  await dialog
    .getByRole("group", {
      name: "Skills (including integration skills)",
      exact: true,
    })
    .getByLabel("Use all enabled", { exact: true })
    .uncheck();
  await screenshot(page, "agent-capability-selection-en.png");
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(selection).toMatchObject({
    mcp_plugins: ["stable-github"],
    skills: [],
  });
  await page.getByTitle("Agent settings", { exact: true }).click();
  await dialog
    .locator("summary")
    .filter({ hasText: "Plugins and skills" })
    .click();
  await expect(
    plugins.getByLabel("Team GitHub", { exact: true }),
  ).toBeChecked();
});

test("renaming an Agent preserves concurrently updated plugin and skill selections", async ({
  page,
}) => {
  mockLangGraphAPI(page);
  let saved = {
    name: "analyst",
    display_name: "Analyst",
    mcp_plugins: ["old-plugin"],
    skills: ["old-skill"],
  };
  let request: Record<string, unknown> | undefined;
  await page.route("**/api/agents", (route) =>
    route.fulfill({ json: { agents: [saved] } }),
  );
  await page.route("**/api/agents/analyst", (route) => {
    if (route.request().method() === "PUT") {
      request = route.request().postDataJSON() as Record<string, unknown>;
      saved = { ...saved, ...request };
    }
    return route.fulfill({ json: saved });
  });
  await page.goto("/workspace/agents");
  await page.getByTitle("Agent settings", { exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByLabel("Display name")).toHaveValue("Analyst");
  // Another editor saves capability selections after this dialog has opened.
  saved = { ...saved, mcp_plugins: ["new-plugin"], skills: ["new-skill"] };
  await dialog.getByLabel("Display name").fill("Renamed analyst");
  await dialog.getByRole("button", { name: "Save", exact: true }).click();
  await expect(dialog).toHaveCount(0);
  expect(request).not.toHaveProperty("mcp_plugins");
  expect(request).not.toHaveProperty("skills");
  expect(saved).toMatchObject({
    display_name: "Renamed analyst",
    mcp_plugins: ["new-plugin"],
    skills: ["new-skill"],
  });
});
