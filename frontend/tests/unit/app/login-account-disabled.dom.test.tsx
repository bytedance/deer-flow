import { afterEach, beforeEach, expect, test, rs } from "@rstest/core";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

import LoginPage from "@/app/(auth)/login/page";
import type * as AuthProviderModule from "@/core/auth/AuthProvider";
import { AuthDisabledContext, useAuth } from "@/core/auth/AuthProvider";
import type * as Setup from "@/core/auth/setup";
import { enUS } from "@/core/i18n/locales/en-US";

// Keep the real module (AuthDisabledContext must be the same object the
// page consumes); override only the hook.
rs.mock("@/core/auth/AuthProvider", () => ({
  ...(rs.requireActual<typeof AuthProviderModule>(
    "@/core/auth/AuthProvider",
  ) as object),
  useAuth: rs.fn(),
}));
rs.mock("@/core/i18n/hooks", () => ({ useI18n: () => ({ t: enUS }) }));
const navigationState = rs.hoisted(() => ({ search: "" }));

rs.mock("next/navigation", () => ({
  useRouter: () => ({ push: rs.fn() }),
  useSearchParams: () => new URLSearchParams(navigationState.search),
}));
rs.mock("next-themes", () => ({
  useTheme: () => ({ theme: "light", resolvedTheme: "light" }),
}));
rs.mock("@/components/ui/flickering-grid", () => ({
  FlickeringGrid: () => null,
}));
rs.mock("@/core/auth/setup", () => ({
  ...(rs.requireActual<typeof Setup>("@/core/auth/setup") as object),
  fetchSetupStatus: rs.fn(async () => ({
    needs_setup: false,
    registration_enabled: true,
  })),
}));

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

beforeEach(() => {
  rs.mocked(useAuth).mockReturnValue({
    isAuthenticated: false,
  } as ReturnType<typeof useAuth>);
  globalThis.fetch = rs.fn(async () =>
    jsonResponse({ providers: [] }),
  ) as unknown as typeof globalThis.fetch;
});
afterEach(() => {
  cleanup();
  rs.clearAllMocks();
  navigationState.search = "";
});

function fillAndSubmit() {
  fireEvent.change(screen.getByLabelText(enUS.login.email), {
    target: { value: "suspended@example.com" },
  });
  fireEvent.change(
    screen.getByLabelText<HTMLInputElement>(enUS.login.password),
    {
      target: { value: "correct-horse-battery" },
    },
  );
  fireEvent.click(screen.getByRole("button", { name: enUS.login.signIn }));
}

test("an account_disabled rejection shows the localized reason", async () => {
  globalThis.fetch = rs.fn(async () =>
    jsonResponse(
      { detail: { code: "account_disabled", message: "Account disabled" } },
      401,
    ),
  ) as unknown as typeof globalThis.fetch;
  render(<LoginPage />);

  await waitFor(() => screen.getByRole("button", { name: enUS.login.signIn }));
  fillAndSubmit();

  expect(
    await screen.findByText(enUS.login.errors.account_disabled),
  ).toBeTruthy();
});

test("other rejections keep showing the backend message", async () => {
  globalThis.fetch = rs.fn(async () =>
    jsonResponse(
      {
        detail: {
          code: "invalid_credentials",
          message: "Incorrect email or password",
        },
      },
      401,
    ),
  ) as unknown as typeof globalThis.fetch;
  render(<LoginPage />);

  await waitFor(() => screen.getByRole("button", { name: enUS.login.signIn }));
  fillAndSubmit();

  expect(await screen.findByText("Incorrect email or password")).toBeTruthy();
});

test("a direct /login visit with a suspended session states the reason", () => {
  render(
    <AuthDisabledContext.Provider value={true}>
      <LoginPage />
    </AuthDisabledContext.Provider>,
  );

  // SSR verdict, not a login attempt: the message is present on mount.
  expect(screen.getByText(enUS.login.errors.account_disabled)).toBeTruthy();
});

test("an ordinary /login visit shows no suspension note", () => {
  render(<LoginPage />);

  expect(screen.queryByText(enUS.login.errors.account_disabled)).toBeNull();
});

test("sign-up keeps the backend message so a disabled account cannot be probed", async () => {
  globalThis.fetch = rs.fn(async () =>
    jsonResponse(
      { detail: { code: "account_disabled", message: "Account disabled" } },
      401,
    ),
  ) as unknown as typeof globalThis.fetch;
  render(<LoginPage />);

  await waitFor(() => screen.getByRole("button", { name: enUS.login.signIn }));
  // Switch to the register form, then submit against the same 401 code.
  const registerTab = screen.getByRole("tab", {
    name: enUS.login.tabRegister,
  });
  await waitFor(() =>
    expect((registerTab as HTMLButtonElement).disabled).toBe(false),
  );
  fireEvent.click(registerTab);
  fireEvent.change(screen.getByLabelText(enUS.login.email), {
    target: { value: "suspended@example.com" },
  });
  fireEvent.change(
    screen.getByLabelText<HTMLInputElement>(enUS.login.password),
    {
      target: { value: "correct-horse-battery" },
    },
  );
  fireEvent.click(
    screen.getByRole("button", { name: enUS.login.createAccount }),
  );

  expect(await screen.findByText("Account disabled")).toBeTruthy();
  expect(screen.queryByText(enUS.login.errors.account_disabled)).toBeNull();
});

test("a known ?error= code shows its localized message", () => {
  navigationState.search = "?error=sso_failed";
  render(<LoginPage />);

  expect(screen.getByText(enUS.login.errors.sso_failed)).toBeTruthy();
});

// The code comes from the URL. An inherited key names no message: `__proto__`
// resolves to an object and the others to functions that `useState` would
// call, so each one crashed the page or showed a junk string.
test.each([
  "__proto__",
  "constructor",
  "valueOf",
  "hasOwnProperty",
  "toString",
])("an inherited ?error=%s shows the generic failure", (code) => {
  navigationState.search = `?error=${code}`;
  render(<LoginPage />);

  expect(screen.getByText(enUS.login.authFailed)).toBeTruthy();
});
