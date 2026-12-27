import { randomUUID } from "node:crypto";

import { expect, test, type BrowserContext } from "@playwright/test";

test.use({ locale: "en-US" });

async function csrfHeaders(context: BrowserContext) {
  const cookie = (await context.cookies()).find((c) => c.name === "csrf_token");
  if (!cookie) throw new Error("Expected the signed-in session's CSRF cookie");
  return { "X-CSRF-Token": cookie.value };
}

test("a catalog-declared text channel supports setup, personal binding and unlink", async ({
  page,
  context,
}) => {
  const provider = "/api/channels/catalog-text";
  const settingsUrl = "/workspace/chats/new?settings=channels";
  const settings = page.getByRole("dialog", { name: "Settings", exact: true });
  const connect = settings.getByRole("button", {
    name: "Connect",
    exact: true,
  });
  const dialog = page.getByRole("dialog", { name: "Connect Catalog Text" });

  // This suite owns its replay Gateway and database. Reset just the fixture
  // transport when a retry reuses an already initialized installation.
  const setup = await page.request.get("/api/v1/auth/setup-status");
  await expect(setup).toBeOK();
  const { needs_setup } = await setup.json();
  const email = "catalog-admin@example.com";
  const password = "catalog-test-admin-123";
  const admin = needs_setup
    ? await page.request.post("/api/v1/auth/initialize", {
        data: { email, password },
      })
    : await page.request.post("/api/v1/auth/login/local", {
        form: { username: email, password },
      });
  await expect(admin).toBeOK();
  if (!needs_setup) {
    await expect(
      await page.request.delete(`${provider}/runtime-config`, {
        headers: await csrfHeaders(context),
      }),
    ).toBeOK();
  }

  await page.goto(settingsUrl);
  await connect.click();
  await dialog.getByLabel("Token", { exact: true }).fill("test-platform-token");
  await dialog.getByRole("button", { name: "Save and connect" }).click();
  await expect(dialog.getByText(/^\/connect \S+$/)).toBeVisible();

  await context.clearCookies();
  const member = await page.request.post("/api/v1/auth/register", {
    data: {
      email: `catalog-${randomUUID()}@example.com`,
      password: "catalog-test-member-123",
    },
  });
  expect(member.status()).toBe(201);
  expect((await member.json()).system_role).toBe("user");
  await page.goto(settingsUrl);
  await expect(
    settings.getByText("Catalog Text", { exact: true }),
  ).toBeVisible();
  await expect(
    settings.getByText(
      "Scheduled task updates: not available for this app yet",
    ),
  ).toBeVisible();
  await expect(
    settings.getByRole("button", { name: "Disable channel" }),
  ).toHaveCount(0);

  const challenge = page.waitForResponse(
    (r) =>
      new URL(r.url()).pathname === `${provider}/connect` &&
      r.request().method() === "POST",
  );
  await connect.click();
  const { attempt_id } = await (await challenge).json();
  const receipt = `${provider}/connect/${attempt_id}`;
  expect(await (await page.request.get(receipt)).json()).toEqual({
    connection_id: null,
  });
  const command = dialog.getByText(/^\/connect \S+$/);
  await expect(command).toBeVisible();

  // Only the external IM is simulated. The browser polls the real receipt
  // and reads the resulting account through the normal Gateway routes.
  const delivered = await page.request.post(
    "/api/test-only/catalog-text/message",
    {
      data: { text: await command.innerText(), event_id: randomUUID() },
      headers: await csrfHeaders(context),
    },
  );
  expect(delivered.status()).toBe(204);
  await dialog.getByRole("button", { name: "Done", exact: true }).click();
  const account = settings
    .getByRole("listitem")
    .filter({ hasText: "Catalog account" });
  await expect(account).toBeVisible();
  await page.goto(settingsUrl);
  await expect(account).toBeVisible();
  const { connection_id } = await (await page.request.get(receipt)).json();
  expect(connection_id).toEqual(expect.any(String));
  const unlinked = page.waitForResponse(
    (r) =>
      new URL(r.url()).pathname ===
        `/api/channels/connections/${connection_id}` &&
      r.request().method() === "DELETE",
  );
  await account.getByRole("button", { name: "Unlink my account" }).click();
  expect((await unlinked).status()).toBe(204);
  await expect(account).toHaveCount(0);
  expect(await (await page.request.get(receipt)).json()).toEqual({
    connection_id: null,
  });
  await expect(
    settings.getByRole("button", { name: "Reconnect", exact: true }),
  ).toBeEnabled();
});
