import { defineConfig, devices } from "@playwright/test";

const baseURL = process.env.PLAYWRIGHT_BASE_URL ?? "http://localhost:3000";
const skipWebServer = process.env.PLAYWRIGHT_SKIP_WEB_SERVER === "1";

// The browser suite pins the Registry URL: the webServer build bakes it in and
// the specs mock exactly this URL. A missed mock then fails fast on the
// reserved .invalid host instead of silently reaching the live Registry, and a
// contributor's own NEXT_PUBLIC_EXTENSION_REGISTRY_URL cannot leak into the
// test build.
export const E2E_EXTENSION_REGISTRY_URL =
  "https://extension-registry.e2e.invalid/catalog.json";

export default defineConfig({
  testDir: "./tests/e2e",
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 2 : 0,
  workers: process.env.CI ? 1 : undefined,
  reporter: process.env.CI ? "github" : "html",
  timeout: 30_000,

  use: {
    baseURL,
    locale: "en-US",
    trace: "on-first-retry",
  },

  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],

  webServer: skipWebServer
    ? undefined
    : {
        command: "pnpm exec next build && pnpm exec next start",
        url: baseURL,
        reuseExistingServer: !process.env.CI,
        timeout: 120_000,
        env: {
          SKIP_ENV_VALIDATION: "1",
          DEER_FLOW_AUTH_DISABLED: "1",
          NEXT_PUBLIC_EXTENSION_REGISTRY_URL: E2E_EXTENSION_REGISTRY_URL,
        },
      },
});
