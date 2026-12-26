import { afterEach, expect, rs, test } from "@rstest/core";

import { LOCAL_SETTINGS_KEY } from "@/core/settings/local";
import {
  NAV_LAYOUT_COOKIE,
  parseNavLayoutCookie,
} from "@/core/settings/nav-layout";
import {
  getBaseSettingsSnapshot,
  subscribe,
  updateLocalSettings,
} from "@/core/settings/store";

function createStorage() {
  const data = new Map<string, string>();
  return {
    getItem: (key: string) => data.get(key) ?? null,
    setItem: (key: string, value: string) => {
      data.set(key, value);
    },
    removeItem: (key: string) => {
      data.delete(key);
    },
    clear: () => {
      data.clear();
    },
  };
}

const layout = {
  version: 1 as const,
  primary: ["search", "agents"],
  more: ["usage"],
};

afterEach(() => {
  rs.unstubAllGlobals();
});

test("persists a customized sidebar layout in the local settings blob", () => {
  const storage = createStorage();
  rs.stubGlobal("window", {
    localStorage: storage,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  });

  updateLocalSettings("navLayout", layout);

  expect(getBaseSettingsSnapshot().navLayout).toEqual(layout);

  const stored = JSON.parse(storage.getItem(LOCAL_SETTINGS_KEY) ?? "{}") as {
    navLayout?: unknown;
  };
  expect(stored.navLayout).toEqual(layout);
});

test("mirrors the saved layout into the cookie the server reads", () => {
  const storage = createStorage();
  const cookieJar = { cookie: "" };
  rs.stubGlobal("window", {
    localStorage: storage,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  });
  rs.stubGlobal("document", cookieJar);

  updateLocalSettings("navLayout", layout);

  const prefix = `${NAV_LAYOUT_COOKIE}=`;
  expect(cookieJar.cookie.startsWith(prefix)).toBe(true);
  const value = cookieJar.cookie.slice(prefix.length).split(";", 1)[0];
  expect(parseNavLayoutCookie(value)).toEqual(layout);
});

test("restores the cookie mirror after the cookie is cleared externally", () => {
  const storage = createStorage();
  const cookieJar = { cookie: "" };
  rs.stubGlobal("window", {
    localStorage: storage,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  });
  rs.stubGlobal("document", cookieJar);

  updateLocalSettings("navLayout", layout);
  const written = cookieJar.cookie;
  expect(written.startsWith(`${NAV_LAYOUT_COOKIE}=`)).toBe(true);

  cookieJar.cookie = "";
  updateLocalSettings("tokenUsage", { headerTotal: false });

  expect(cookieJar.cookie).toBe(written);
});

test("repairs a stale layout cookie when no account session is active", () => {
  const storage = createStorage();
  const prefix = `${NAV_LAYOUT_COOKIE}=`;
  const existing = encodeURIComponent(
    JSON.stringify({ version: 1, primary: ["agents"], more: [] }),
  );
  const cookieJar = { cookie: "" };
  rs.stubGlobal("window", {
    localStorage: storage,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  });
  rs.stubGlobal("document", cookieJar);

  // Establish the device layout in this test instead of relying on module state
  // left by an earlier test.
  updateLocalSettings("navLayout", layout);
  cookieJar.cookie = `${prefix}${existing}`;

  const unsubscribe = subscribe(() => undefined);

  const written = cookieJar.cookie.slice(prefix.length).split(";", 1)[0];
  expect(parseNavLayoutCookie(written)).toEqual(layout);
  unsubscribe();
});

test("keeps the nav layout reference across unrelated settings updates", () => {
  rs.stubGlobal("window", {
    localStorage: createStorage(),
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  });
  const before = getBaseSettingsSnapshot().navLayout;

  updateLocalSettings("tokenUsage", { headerTotal: false });

  // The sidebar selects navLayout out of the store; an unrelated update must
  // not change its identity or the sidebar re-renders for nothing.
  expect(getBaseSettingsSnapshot().navLayout).toBe(before);
});
