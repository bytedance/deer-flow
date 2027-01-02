import { once } from "node:events";
import { createServer, type Server } from "node:http";

import { expect, test, type Page } from "@playwright/test";

const SETUP_STATUS_URL = "**/api/v1/auth/setup-status";
const SERVICE_UNAVAILABLE_TITLE = "Service temporarily unavailable";
const GATEWAY_PORT = 65535;
const DISABLED_SESSION = "e2e-disabled-session";
const OTHER_SESSION = "e2e-other-session";

async function mockSetupStatusRecovery(
  page: Page,
  recoveredStatus: {
    needs_setup: boolean;
    registration_enabled?: boolean;
  },
) {
  let requestCount = 0;

  await page.route(SETUP_STATUS_URL, (route) => {
    if (route.request().method() !== "GET") {
      return route.fallback();
    }

    requestCount += 1;
    if (requestCount === 1) {
      return route.fulfill({
        status: 503,
        contentType: "application/json",
        body: JSON.stringify({ detail: "Gateway unavailable" }),
      });
    }

    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify(recoveredStatus),
    });
  });

  return () => requestCount;
}

test.describe("auth setup-status recovery", () => {
  test.beforeEach(async ({ page }) => {
    await page.route("**/api/v1/auth/providers", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ providers: [] }),
      }),
    );
  });

  test("login restores registration after setup-status retry", async ({
    page,
  }) => {
    const getRequestCount = await mockSetupStatusRecovery(page, {
      needs_setup: false,
      registration_enabled: true,
    });

    await page.goto("/login");

    await expect(page.getByText(SERVICE_UNAVAILABLE_TITLE)).toBeVisible();
    await expect(page.getByRole("button", { name: "Sign In" })).toBeEnabled();
    await expect(
      page.getByRole("button", { name: /Don't have an account/i }),
    ).toHaveCount(0);
    expect(getRequestCount()).toBe(1);

    await page.getByRole("button", { name: "Try again" }).click();

    await expect
      .poll(getRequestCount, { message: "setup-status should be retried" })
      .toBe(2);
    await expect(page.getByText(SERVICE_UNAVAILABLE_TITLE)).toBeHidden();
    await expect(
      page.getByRole("button", { name: /Don't have an account/i }),
    ).toBeVisible();
  });

  test("setup restores the administrator form after setup-status retry", async ({
    page,
  }) => {
    const getRequestCount = await mockSetupStatusRecovery(page, {
      needs_setup: true,
    });

    await page.goto("/setup");

    await expect(page.getByText(SERVICE_UNAVAILABLE_TITLE)).toBeVisible();
    await expect(page.getByRole("button", { name: "Try again" })).toBeVisible();
    expect(getRequestCount()).toBe(1);

    await page.getByRole("button", { name: "Try again" }).click();

    await expect
      .poll(getRequestCount, { message: "setup-status should be retried" })
      .toBe(2);
    await expect(page.getByText(SERVICE_UNAVAILABLE_TITLE)).toBeHidden();
    await expect(
      page.getByRole("button", { name: "Create Admin Account" }),
    ).toBeVisible();
    await expect(page.getByRole("textbox", { name: "Email" })).toBeVisible();
  });
});

test.describe("login with the session of a disabled account", () => {
  const replies = new Map<string, { status: number; body: object }>([
    [
      DISABLED_SESSION,
      {
        status: 401,
        body: {
          detail: { code: "account_disabled", message: "Account disabled" },
        },
      },
    ],
    [
      OTHER_SESSION,
      {
        status: 200,
        body: { id: "u-2", email: "other@example.com", system_role: "user" },
      },
    ],
  ]);
  let gateway: Server;

  test.beforeAll(async () => {
    gateway = createServer((request, response) => {
      const session = /(?:^|; )access_token=([^;]*)/.exec(
        request.headers.cookie ?? "",
      )?.[1];
      const reply = session ? replies.get(session) : undefined;
      if (request.url !== "/api/v1/auth/me" || !reply) {
        request.socket.destroy();
        return;
      }
      response.writeHead(reply.status, { "Content-Type": "application/json" });
      response.end(JSON.stringify(reply.body));
    });
    gateway.listen(GATEWAY_PORT, "127.0.0.1");
    await once(gateway, "listening");
  });

  test.afterAll(async () => {
    gateway.closeAllConnections();
    gateway.close();
    await once(gateway, "close");
  });

  test("states the reason and lets another account sign in", async ({
    baseURL,
    context,
    page,
  }) => {
    await context.addCookies([
      { name: "access_token", value: DISABLED_SESSION, url: baseURL },
    ]);
    await page.route("**/api/v1/auth/providers", (route) =>
      route.fulfill({ json: { providers: [] } }),
    );
    await page.route("**/api/v1/auth/setup-status", (route) =>
      route.fulfill({ json: { needs_setup: false } }),
    );
    await page.route("**/api/v1/auth/login/local", (route) =>
      route.fulfill({
        headers: { "Set-Cookie": `access_token=${OTHER_SESSION}; Path=/` },
        json: { expires_in: 3600, needs_setup: false },
      }),
    );

    const document = await page.goto("/login");

    expect(document?.status()).toBe(200);
    await expect(
      page.getByText(
        "This account has been disabled. Contact your administrator.",
      ),
    ).toBeVisible();

    await page.locator("#email").fill("other@example.com");
    await page.locator("#password").fill("synthetic-password");
    const signIn = page.waitForRequest("**/api/v1/auth/login/local");
    await page.getByRole("button", { name: "Sign In" }).click();

    expect((await signIn).postData()).toContain("username=other%40example.com");
    await expect(page).toHaveURL("/workspace/chats/new");
    // The workspace opens without the Gateway too, so ask for the account itself.
    await page.goto("/workspace/chats/new?settings=account");
    const dialog = page.getByRole("dialog", { name: "Settings", exact: true });
    await expect(
      dialog.getByText("other@example.com", { exact: true }),
    ).toBeVisible();
  });
});
