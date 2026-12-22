import { mkdir } from "node:fs/promises";
import path from "node:path";

import { expect, test } from "@playwright/test";

import { E2E_EXTENSION_REGISTRY_URL } from "../../playwright.config";

import { mockLangGraphAPI } from "./utils/mock-api";

const modulePath = `/api/plugins/modules/teams.v1/${"a".repeat(64)}.mjs`;
const moduleSource = `export default {
  apiVersion: 1, module: "teams.v1",
  surfaces: [{ id: "teams", slot: "page", title: "Agent teams",
    navigation: {label: "Agent teams", labelZh: "Agent 团队"},
    mount(root) {
      const heading = document.createElement("h2");
      heading.textContent = "Team workspace loaded";
      root.append(heading);
      return {dispose() { heading.remove(); }};
    }
  }]
};`;

const agentTeamsListing = {
  kind: "extension",
  id: "deer-flow/deerflow-extension-agent-teams",
  namespace: "community.agent-teams",
  icon: "users",
  distribution: {
    type: "pypi",
    package: "deerflow-extension-agent-teams",
  },
  repository_url: "https://github.com/deer-flow/deerflow-extension-agent-teams",
  locales: {
    en: {
      title: "Agent teams",
      description: "Teams",
      usage: [{ title: "Build your team", description: "Start" }],
    },
    zh: {
      title: "Agent 团队",
      description: "团队",
      usage: [{ title: "组建你的团队", description: "开始" }],
    },
  },
};

for (const locale of ["zh-CN", "en-US"]) {
  test(`extension detail opens its installed page and fits desktop/mobile (${locale})`, async ({
    page,
    baseURL,
  }) => {
    test.setTimeout(120_000);
    const errors: string[] = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page
      .context()
      .addCookies([{ name: "locale", value: locale, url: baseURL! }]);
    mockLangGraphAPI(page, { threads: [] });
    await page.route(E2E_EXTENSION_REGISTRY_URL, (route) =>
      route.fulfill({
        json: {
          schema_version: 1,
          entries: [agentTeamsListing],
        },
      }),
    );
    await page.route("**/api/plugins", (route) =>
      route.fulfill({
        json: [
          {
            namespace: "community.agent-teams",
            module: "teams.v1",
            entry: modulePath,
            title: "Team Expenses",
            description: "Team work",
            settings: { enabled: true },
          },
        ],
      }),
    );
    await page.route(`**${modulePath}`, (route) =>
      route.fulfill({ contentType: "text/javascript", body: moduleSource }),
    );
    await page.setViewportSize({ width: 1512, height: 1050 });
    await page.goto(
      "/workspace/capabilities?tab=extensions&extension=community.agent-teams",
    );
    const zh = locale === "zh-CN";
    const open = page.getByRole("link", {
      name: zh ? "打开 Team Expenses" : "Open Team Expenses",
      exact: true,
    });
    await expect(open).toHaveAttribute(
      "href",
      "/workspace/extensions/community.agent-teams/teams",
    );
    await expect(
      page.getByRole("heading", {
        name: zh
          ? "同一命名空间的 Registry 条目"
          : "Registry listing with the same namespace",
        exact: true,
      }),
    ).toBeVisible();
    await expect(
      page.getByText("deerflow-extension-agent-teams", { exact: true }),
    ).toBeVisible();
    const directory = process.env.CAPABILITY_SCREENSHOT_DIR;
    if (directory) {
      await mkdir(directory, { recursive: true });
      await page.screenshot({
        path: path.join(directory, `extension-detail-${locale}-desktop.png`),
        fullPage: true,
      });
    }
    await open.click();
    await expect(page).toHaveURL(
      /\/workspace\/extensions\/community\.agent-teams\/teams$/,
      { timeout: 30_000 },
    );
    await expect(
      page.getByRole("heading", { name: "Team workspace loaded" }),
    ).toBeVisible();
    await page.goto(
      "/workspace/capabilities?tab=extensions&extension=community.agent-teams",
    );
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(open).toBeInViewport({ ratio: 1 });
    await expect
      .poll(() =>
        page.evaluate(
          () => document.documentElement.scrollWidth - window.innerWidth,
        ),
      )
      .toBe(0);
    const article = page.getByRole("article");
    expect(
      await article.evaluate((node) => node.scrollWidth - node.clientWidth),
    ).toBe(0);
    if (directory)
      await page.screenshot({
        path: path.join(directory, `extension-detail-${locale}-mobile.png`),
        fullPage: true,
      });
    await page
      .getByText(zh ? "技术信息" : "Technical details", { exact: true })
      .click();
    await expect(
      page.getByText("deerflow-extension-agent-teams", { exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", {
        name: zh ? "刷新扩展" : "Refresh extensions",
        exact: true,
      }),
    ).toBeVisible();
    await page
      .getByRole("button", {
        name: zh ? "全部扩展" : "All extensions",
        exact: true,
      })
      .click();
    await expect(
      page.getByPlaceholder(
        zh ? "按名称或用途搜索扩展" : "Search extensions by name or purpose",
      ),
    ).toBeVisible();
    expect(errors).toEqual([]);
  });
}

test("the empty search result waits for the Registry response", async ({
  page,
  baseURL,
}) => {
  await page
    .context()
    .addCookies([{ name: "locale", value: "en-US", url: baseURL! }]);
  mockLangGraphAPI(page, { threads: [] });
  await page.route("**/api/plugins", (route) => route.fulfill({ json: [] }));
  let releaseRegistry: (() => void) | undefined;
  await page.route(E2E_EXTENSION_REGISTRY_URL, async (route) => {
    await new Promise<void>((resolve) => {
      releaseRegistry = resolve;
    });
    await route.fulfill({
      json: { schema_version: 1, entries: [agentTeamsListing] },
    });
  });
  await page.goto("/workspace/capabilities?tab=extensions");
  const search = page.getByPlaceholder("Search extensions by name or purpose");
  await expect(search).toBeVisible();
  // The catalog request stays parked, so the gallery is still waiting on it.
  await expect.poll(() => releaseRegistry !== undefined).toBeTruthy();
  await expect(
    page.getByText("Loading extensions…", { exact: true }).first(),
  ).toBeVisible();
  // The term matches no bundled or installed entry; with the Registry response
  // still in flight, the gallery must not announce an empty result yet.
  await search.fill("deerflow-extension-agent-teams");
  await expect(
    page.getByText("No matching extensions.", { exact: true }),
  ).toBeHidden();
  const release = releaseRegistry;
  if (!release) throw new Error("The Registry request never arrived");
  release();
  await expect(
    page.getByRole("article").filter({ hasText: "Agent teams" }),
  ).toBeVisible();
});
