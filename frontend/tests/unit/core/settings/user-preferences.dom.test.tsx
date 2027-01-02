import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { StrictMode, useSyncExternalStore } from "react";
import { hydrateRoot, type Root } from "react-dom/client";
import { renderToString } from "react-dom/server";

import { QueryClientProvider } from "@/components/query-client-provider";
import { AuthQueryScopeContext } from "@/core/auth/query-scope";
import {
  DEFAULT_LOCAL_SETTINGS,
  getLocalSettings,
  LOCAL_SETTINGS_KEY,
} from "@/core/settings/local";
import {
  createDefaultNavLayout,
  encodeNavLayoutCookie,
  NAV_LAYOUT_COOKIE,
  parseNavLayoutCookie,
  type NavLayout,
} from "@/core/settings/nav-layout";
import { parsePreferences } from "@/core/settings/preferences-sync";
import {
  getSavedContextSnapshot,
  getBaseSettingsSnapshot,
  getThreadModelSnapshot,
  resolveThreadContext,
  selectThreadModel,
  subscribe,
  updateLocalSettings,
} from "@/core/settings/store";
import { startUserPreferences } from "@/core/settings/user-preferences";
import { UserPreferencesBoundary } from "@/core/settings/user-preferences-boundary";

const mocks = rs.hoisted(() => ({
  user: { id: "alice" },
  authKnown: true,
  fetch: rs.fn(),
}));
rs.mock("@/core/auth/AuthProvider", () => ({
  useAuth: () => ({ user: mocks.user, authKnown: mocks.authKnown }),
}));
rs.mock("@/core/config", () => ({ getBackendBaseURL: () => "" }));
rs.mock("@/core/static-mode", () => ({ isStaticWebsiteOnly: () => false }));
rs.mock("@/core/api/fetcher", () => ({ fetch: mocks.fetch }));

function Consumer() {
  const settings = useSyncExternalStore(
    subscribe,
    getBaseSettingsSnapshot,
    () => DEFAULT_LOCAL_SETTINGS,
  );
  return (
    <output>{`${settings.notification.enabled}:${settings.context.model_name ?? "default"}:${settings.context.mode ?? "default"}`}</output>
  );
}
function Workspace({
  initialNavLayout,
}: { initialNavLayout?: NavLayout } = {}) {
  return (
    <UserPreferencesBoundary initialNavLayout={initialNavLayout}>
      <Consumer />
    </UserPreferencesBoundary>
  );
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  document.cookie = `${NAV_LAYOUT_COOKIE}=; path=/; max-age=0`;
  mocks.user = { id: "alice" };
  mocks.authKnown = true;
  mocks.fetch.mockReset();
});
afterEach(() => {
  cleanup();
});

function rawCookieValue() {
  const pair = document.cookie
    .split("; ")
    .find((entry) => entry.startsWith(`${NAV_LAYOUT_COOKIE}=`));
  return pair?.slice(NAV_LAYOUT_COOKIE.length + 1);
}

function cookieLayout() {
  return parseNavLayoutCookie(rawCookieValue());
}

function overrideLocalStorageSetItem(
  write: (
    original: (key: string, value: string) => void,
    key: string,
    value: string,
  ) => void,
) {
  const original = window.localStorage.setItem.bind(window.localStorage);
  Object.defineProperty(window.localStorage, "setItem", {
    configurable: true,
    writable: true,
    value(key: string, value: string) {
      write(original, key, value);
    },
  });
  return () => {
    Object.defineProperty(window.localStorage, "setItem", {
      configurable: true,
      writable: true,
      value: original,
    });
  };
}

function overrideLocalStorageRemoveItem(
  write: (original: (key: string) => void, key: string) => void,
) {
  const original = window.localStorage.removeItem.bind(window.localStorage);
  Object.defineProperty(window.localStorage, "removeItem", {
    configurable: true,
    writable: true,
    value(key: string) {
      write(original, key);
    },
  });
  return () => {
    Object.defineProperty(window.localStorage, "removeItem", {
      configurable: true,
      writable: true,
      value: original,
    });
  };
}

function overrideSessionStorageSetItem(
  write: (
    original: (key: string, value: string) => void,
    key: string,
    value: string,
  ) => void,
) {
  const original = window.sessionStorage.setItem.bind(window.sessionStorage);
  Object.defineProperty(window.sessionStorage, "setItem", {
    configurable: true,
    writable: true,
    value(key: string, value: string) {
      write(original, key, value);
    },
  });
  return () => {
    Object.defineProperty(window.sessionStorage, "setItem", {
      configurable: true,
      writable: true,
      value: original,
    });
  };
}

const CUSTOM_LAYOUT = {
  version: 1 as const,
  primary: ["chats", "search"],
  more: ["usage"],
};

const OTHER_LAYOUT = {
  version: 1 as const,
  primary: ["agents"],
  more: [],
};

const EDITED_LAYOUT = {
  version: 1 as const,
  primary: ["scheduled-tasks"],
  more: ["agents"],
};

describe("account sidebar layout", () => {
  it("applies the account layout over the device layout and mirrors the cookie", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: null }),
    );
    render(<Workspace />);
    // null means the account has no layout: the default menu, not the device's.
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    expect(cookieLayout()).toEqual(createDefaultNavLayout());
    // The device layout stays in the shared key and nothing is written back.
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(
      mocks.fetch.mock.calls.every(([, init]) => init.method === "GET"),
    ).toBe(true);
  });

  it("sends a layout edit and keeps it out of the shared device key", async () => {
    const patches: unknown[] = [];
    let server: Record<string, unknown> = { nav_layout: null };
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        const patch = JSON.parse(init.body as string);
        patches.push(patch);
        server = { ...server, ...patch };
        return new Response(null, { status: 204 });
      }
      return Response.json(server);
    });
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalled());
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: CUSTOM_LAYOUT }]),
    );
    expect(getLocalSettings().navLayout).toEqual(createDefaultNavLayout());
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    // An unrelated settings save must neither re-send nor leak the layout.
    act(() => updateLocalSettings("tokenUsage", { headerTotal: false }));
    await act(async () => {
      await Promise.resolve();
    });
    expect(patches).toEqual([{ nav_layout: CUSTOM_LAYOUT }]);
    expect(getLocalSettings().navLayout).toEqual(createDefaultNavLayout());
  });

  it("keeps layout edits device-local on an older Gateway and keeps a persisted one", async () => {
    sessionStorage.setItem(
      "deerflow.preferences.alice.pending",
      JSON.stringify({ nav_layout: CUSTOM_LAYOUT }),
    );
    const patches: unknown[] = [];
    let hold = true;
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      // No nav_layout key: this Gateway predates the field and would 422.
      if (hold) {
        hold = false;
        return new Promise<Response>((resolve) => {
          release = resolve;
        });
      }
      return Response.json({ notification_enabled: true, mode: null });
    });
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    // The persisted layout edit stays visible until the read resolves.
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    release(Response.json({ notification_enabled: true, mode: null }));
    await waitFor(() =>
      expect(
        JSON.parse(
          sessionStorage.getItem("deerflow.preferences.alice.pending") ?? "{}",
        ),
      ).toEqual({}),
    );
    // The persisted layout survives the demotion to a device-local setting.
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    act(() => updateLocalSettings("navLayout", OTHER_LAYOUT));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
    act(() => updateLocalSettings("notification", { enabled: false }));
    await waitFor(() =>
      expect(patches).toEqual([{ notification_enabled: false }]),
    );
    // The layout edit stays in this browser's shared key.
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
  });

  it("keeps a layout edited before the first read against an older Gateway", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    localStorage.setItem(
      "deerflow.preferences.alice",
      JSON.stringify({ nav_layout: OTHER_LAYOUT }),
    );
    const patches: unknown[] = [];
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      if (!release) {
        return new Promise<Response>((resolve) => {
          release = resolve;
        });
      }
      // No nav_layout key: this Gateway predates the field and would 422.
      return Response.json({ notification_enabled: true, mode: null });
    });
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    release(Response.json({ notification_enabled: true, mode: null }));
    await waitFor(() =>
      expect(
        JSON.parse(
          sessionStorage.getItem("deerflow.preferences.alice.pending") ?? "{}",
        ),
      ).toEqual({}),
    );
    // The session edit survives the demotion instead of reverting to the old
    // device layout or the discarded account cache.
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    act(() => updateLocalSettings("notification", { enabled: false }));
    await waitFor(() =>
      expect(patches).toEqual([{ notification_enabled: false }]),
    );
  });

  it("keeps a device-owned layout edited after a failed storage write when preferences update", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      // Older Gateway: no nav_layout key.
      return Response.json({ notification_enabled: false, mode: null });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().notification.enabled).toBe(false),
    );
    const restoreSetItem = overrideLocalStorageSetItem(() => {
      throw new DOMException("quota", "QuotaExceededError");
    });
    try {
      act(() => updateLocalSettings("navLayout", OTHER_LAYOUT));
      expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
      expect(cookieLayout()).toEqual(OTHER_LAYOUT);
      act(() => updateLocalSettings("notification", { enabled: true }));
      // The notification publish must keep the in-memory device layout when
      // its last device-storage write failed instead of reloading the stale key.
      expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
      expect(cookieLayout()).toEqual(OTHER_LAYOUT);
      await waitFor(() =>
        expect(patches).toEqual([{ notification_enabled: true }]),
      );
      expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
      expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    } finally {
      restoreSetItem();
    }
  });

  it("keeps an unsaved device layout when another tab writes unrelated local settings", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ notification_enabled: false, mode: null }),
    );
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().notification.enabled).toBe(false),
    );
    const externalSetItem = window.localStorage.setItem.bind(
      window.localStorage,
    );
    const restoreSetItem = overrideLocalStorageSetItem(() => {
      throw new DOMException("quota", "QuotaExceededError");
    });
    try {
      act(() => updateLocalSettings("navLayout", OTHER_LAYOUT));
      expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
      expect(cookieLayout()).toEqual(OTHER_LAYOUT);
      const shared = JSON.stringify({ navLayout: CUSTOM_LAYOUT });
      act(() => {
        externalSetItem(LOCAL_SETTINGS_KEY, shared);
        window.dispatchEvent(
          new StorageEvent("storage", {
            key: LOCAL_SETTINGS_KEY,
            newValue: shared,
          }),
        );
      });
      // The unrelated write in another tab must not replace the layout this
      // tab is still holding because its own device-storage write failed.
      expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
      expect(cookieLayout()).toEqual(OTHER_LAYOUT);
      expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    } finally {
      restoreSetItem();
    }
  });

  it("adopts another tab's explicit layout over this tab's failed local save", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ notification_enabled: false, mode: null }),
    );
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().notification.enabled).toBe(false),
    );
    const externalSetItem = window.localStorage.setItem.bind(
      window.localStorage,
    );
    const restoreSetItem = overrideLocalStorageSetItem(() => {
      throw new DOMException("quota", "QuotaExceededError");
    });
    try {
      act(() => updateLocalSettings("navLayout", OTHER_LAYOUT));
      expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
      expect(cookieLayout()).toEqual(OTHER_LAYOUT);
      const shared = JSON.stringify({ navLayout: EDITED_LAYOUT });
      act(() => {
        externalSetItem(LOCAL_SETTINGS_KEY, shared);
        window.dispatchEvent(
          new StorageEvent("storage", {
            key: LOCAL_SETTINGS_KEY,
            newValue: shared,
            storageArea: localStorage,
          }),
        );
      });
      // A different shared layout is another tab's explicit edit, not an
      // unrelated write; adopt it instead of keeping the stale unsaved value.
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
      expect(cookieLayout()).toEqual(EDITED_LAYOUT);
      expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
    } finally {
      restoreSetItem();
    }
  });

  it("does not leak a synced account layout into device storage on a later older-Gateway read", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    const patches: unknown[] = [];
    let reads = 0;
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      reads += 1;
      if (reads === 1) {
        return new Promise<Response>((resolve) => {
          release = resolve;
        });
      }
      // A later refresh on an older Gateway must not absorb the synced layout
      // into the shared device key.
      return Response.json({ notification_enabled: true, mode: null });
    });
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    // Edit before the first read; it is pushed once the read confirms support.
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    release(Response.json({ nav_layout: null }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ nav_layout: EDITED_LAYOUT });
    // The layout reached the account and stayed out of the device key.
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );

    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    await waitFor(() => expect(reads).toBe(2));
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
  });

  it("keeps the newest of repeated pre-read layout edits against an older Gateway", async () => {
    const patches: unknown[] = [];
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return new Promise<Response>((resolve) => {
        release = resolve;
      });
    });
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    act(() => updateLocalSettings("navLayout", OTHER_LAYOUT));
    expect(
      JSON.parse(
        sessionStorage.getItem("deerflow.preferences.alice.pending") ?? "{}",
      ),
    ).toEqual({ nav_layout: OTHER_LAYOUT });
    release(Response.json({ notification_enabled: true, mode: null }));
    await waitFor(() =>
      expect(
        JSON.parse(
          sessionStorage.getItem("deerflow.preferences.alice.pending") ?? "{}",
        ),
      ).toEqual({}),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(cookieLayout()).toEqual(OTHER_LAYOUT);
    expect(patches).toEqual([]);
  });

  it("keeps a pre-read layout edit when another tab saves device settings before the read", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    const patches: unknown[] = [];
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return new Promise<Response>((resolve) => {
        release = resolve;
      });
    });
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          notification: { enabled: false },
        }),
      );
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    // The other tab's device save must not replace this tab's pending edit.
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    release(Response.json({ notification_enabled: true, mode: null }));
    await waitFor(() =>
      expect(
        JSON.parse(
          sessionStorage.getItem("deerflow.preferences.alice.pending") ?? "{}",
        ),
      ).toEqual({}),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(patches).toEqual([]);
  });

  it("restores the device layout when a cached account layout meets an older Gateway", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    localStorage.setItem(
      "deerflow.preferences.alice",
      JSON.stringify({ nav_layout: OTHER_LAYOUT }),
    );
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      // No nav_layout key: the Gateway was rolled back to an older version.
      return Response.json({ notification_enabled: true, mode: null });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    act(() => updateLocalSettings("notification", { enabled: false }));
    await waitFor(() =>
      expect(patches).toEqual([{ notification_enabled: false }]),
    );
    // The cached account layout did not leak into the device key.
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
  });

  it("keeps a layout edited before the first read across a reload", async () => {
    mocks.fetch.mockImplementation(
      () => new Promise<Response>(() => undefined),
    );
    const view = render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    expect(
      JSON.parse(
        sessionStorage.getItem("deerflow.preferences.alice.pending") ?? "{}",
      ),
    ).toEqual({ nav_layout: CUSTOM_LAYOUT });
    // A reload (a fresh session) replays the edit like any other preference.
    view.unmount();
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: null });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: CUSTOM_LAYOUT }]),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
  });

  it("lets a newer pre-read edit replace a stale pending layout", async () => {
    sessionStorage.setItem(
      "deerflow.preferences.alice.pending",
      JSON.stringify({ nav_layout: OTHER_LAYOUT }),
    );
    const patches: unknown[] = [];
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return new Promise<Response>((resolve) => {
        release = resolve;
      });
    });
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    release(Response.json({ nav_layout: null }));
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: CUSTOM_LAYOUT }]),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
  });

  it("keeps a pre-read layout edit when another preference changes first", async () => {
    localStorage.setItem(
      "deerflow.preferences.alice",
      JSON.stringify({
        nav_layout: OTHER_LAYOUT,
        notification_enabled: true,
      }),
    );
    const patches: unknown[] = [];
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return new Promise<Response>((resolve) => {
        release = resolve;
      });
    });
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    act(() => updateLocalSettings("notification", { enabled: false }));
    release(
      Response.json({
        nav_layout: OTHER_LAYOUT,
        notification_enabled: true,
      }),
    );
    await waitFor(() =>
      expect(patches).toEqual([
        { nav_layout: CUSTOM_LAYOUT, notification_enabled: false },
      ]),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(getBaseSettingsSnapshot().notification.enabled).toBe(false);
  });

  it("lets an explicit edit replace a malformed current-version layout", async () => {
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({
        nav_layout: { version: 1, primary: "chats", more: [] },
        notification_enabled: false,
      });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().notification.enabled).toBe(false),
    );
    act(() => updateLocalSettings("notification", { enabled: true }));
    await waitFor(() =>
      expect(patches).toEqual([{ notification_enabled: true }]),
    );
    // Routine saves leave the malformed account layout untouched.
    expect(getBaseSettingsSnapshot().navLayout).toEqual(
      createDefaultNavLayout(),
    );

    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    await waitFor(() =>
      expect(patches).toEqual([
        { notification_enabled: true },
        { nav_layout: CUSTOM_LAYOUT },
      ]),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(createDefaultNavLayout());
  });

  it("applies the server's null over a cached account layout", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    localStorage.setItem(
      "deerflow.preferences.alice",
      JSON.stringify({ nav_layout: OTHER_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: null }),
    );
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    expect(cookieLayout()).toEqual(createDefaultNavLayout());
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(
      mocks.fetch.mock.calls.every(([, init]) => init.method === "GET"),
    ).toBe(true);
  });

  it("keeps the edited layout device-local when the Gateway rejects nav_layout on PATCH", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        const patch = JSON.parse(init.body as string);
        patches.push(patch);
        if ("nav_layout" in patch) {
          return Response.json(
            {
              detail: [
                {
                  type: "extra_forbidden",
                  loc: ["body", "nav_layout"],
                  msg: "Extra inputs are not permitted",
                },
              ],
            },
            { status: 422 },
          );
        }
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: null, notification_enabled: true });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    await waitFor(() =>
      expect(patches).toContainEqual({ nav_layout: CUSTOM_LAYOUT }),
    );
    // After the rejection the edit stays on this device instead of returning
    // to the layout this browser had before the session.
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    act(() => updateLocalSettings("notification", { enabled: false }));
    await waitFor(() =>
      expect(patches).toContainEqual({ notification_enabled: false }),
    );
    // Later layout edits stay local and the rejected field is not sent again.
    act(() => updateLocalSettings("navLayout", OTHER_LAYOUT));
    await act(async () => {
      await Promise.resolve();
    });
    const layoutPatches = patches.filter(
      (patch) =>
        typeof patch === "object" && patch !== null && "nav_layout" in patch,
    );
    expect(layoutPatches).toHaveLength(1);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
  });

  it("keeps a newer in-flight edit when an older layout PATCH is rejected", async () => {
    const patches: unknown[] = [];
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        const patch = JSON.parse(init.body as string);
        patches.push(patch);
        if ("nav_layout" in patch) {
          return new Promise<Response>((resolve) => {
            release = resolve;
          });
        }
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: null, notification_enabled: true });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    await waitFor(() =>
      expect(patches).toContainEqual({ nav_layout: CUSTOM_LAYOUT }),
    );
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    release(
      Response.json(
        {
          detail: [
            {
              type: "extra_forbidden",
              loc: ["body", "nav_layout"],
              msg: "Extra inputs are not permitted",
            },
          ],
        },
        { status: 422 },
      ),
    );
    await waitFor(() =>
      expect(
        JSON.parse(
          sessionStorage.getItem("deerflow.preferences.alice.pending") ?? "{}",
        ),
      ).toEqual({}),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    act(() => updateLocalSettings("notification", { enabled: false }));
    await waitFor(() =>
      expect(patches).toContainEqual({ notification_enabled: false }),
    );
    expect(
      patches.filter(
        (patch) =>
          typeof patch === "object" && patch !== null && "nav_layout" in patch,
      ),
    ).toHaveLength(1);
  });

  it("treats a nested validation error for nav_layout as a field rejection", async () => {
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        const patch = JSON.parse(init.body as string);
        patches.push(patch);
        if ("nav_layout" in patch) {
          return Response.json(
            {
              detail: [
                {
                  type: "string_type",
                  loc: ["body", "nav_layout", "primary"],
                  msg: "Input should be a valid string",
                },
              ],
            },
            { status: 422 },
          );
        }
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: null, notification_enabled: true });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    act(() => {
      updateLocalSettings("navLayout", CUSTOM_LAYOUT);
      updateLocalSettings("notification", { enabled: false });
    });
    await waitFor(() =>
      expect(patches).toContainEqual({ notification_enabled: false }),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(getBaseSettingsSnapshot().notification.enabled).toBe(false);
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(
      patches.filter((patch) => "nav_layout" in (patch as object)),
    ).toHaveLength(1);
  });

  it("does not touch the outbox or device layout when a 422 arrives after unmount", async () => {
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        return new Promise<Response>((resolve) => {
          release = resolve;
        });
      }
      return Response.json({ nav_layout: null, notification_enabled: true });
    });
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    await waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(([, init]) => init.method === "PATCH"),
      ).toBe(true),
    );
    const pendingBefore = sessionStorage.getItem(
      "deerflow.preferences.alice.pending",
    );
    expect(JSON.parse(pendingBefore ?? "{}")).toEqual({
      nav_layout: CUSTOM_LAYOUT,
    });
    view.unmount();
    release(
      Response.json(
        { detail: [{ loc: ["body", "nav_layout"] }] },
        { status: 422 },
      ),
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(sessionStorage.getItem("deerflow.preferences.alice.pending")).toBe(
      pendingBefore,
    );
    expect(getLocalSettings().navLayout).toEqual(createDefaultNavLayout());
  });

  it("restores the account layout cookie when it is cleared externally", async () => {
    const accountLayout = {
      version: 1 as const,
      primary: ["agents"],
      more: [],
    };
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: accountLayout }),
    );
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(accountLayout),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=; path=/; max-age=0`;
    expect(cookieLayout()).toBeUndefined();
    act(() => {
      window.dispatchEvent(
        new StorageEvent("storage", { key: "deerflow.preferences.alice" }),
      );
    });
    await waitFor(() => expect(cookieLayout()).toEqual(accountLayout));
  });

  it("keeps the server-painted layout and cookie until the account read resolves", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          release = resolve;
        }),
    );
    render(<Workspace initialNavLayout={OTHER_LAYOUT} />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
    expect(cookieLayout()).toEqual(OTHER_LAYOUT);
    release(Response.json({ nav_layout: null }));
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    expect(cookieLayout()).toEqual(createDefaultNavLayout());
  });

  it("prefers the server-painted layout over a differing account cache before the read", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    localStorage.setItem(
      "deerflow.preferences.alice",
      JSON.stringify({ nav_layout: CUSTOM_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          release = resolve;
        }),
    );
    render(<Workspace initialNavLayout={OTHER_LAYOUT} />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
    expect(cookieLayout()).toEqual(OTHER_LAYOUT);
    release(Response.json({ nav_layout: null }));
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
  });

  it("leaves an unreadable layout cookie untouched until a readable layout arrives", async () => {
    const future = { version: 2, primary: ["chats"], more: [] };
    const raw = encodeURIComponent(JSON.stringify(future));
    document.cookie = `${NAV_LAYOUT_COOKIE}=${raw}; path=/`;
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    localStorage.setItem(
      "deerflow.preferences.alice",
      JSON.stringify({ nav_layout: OTHER_LAYOUT }),
    );
    let hold = true;
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        throw new Error("unexpected PATCH");
      }
      if (hold) {
        hold = false;
        return new Promise<Response>((resolve) => {
          release = resolve;
        });
      }
      return Response.json({
        nav_layout: future,
        notification_enabled: false,
      });
    });
    const view = render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    expect(rawCookieValue()).toBe(raw);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    release(Response.json({ nav_layout: future, notification_enabled: false }));
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().notification.enabled).toBe(false),
    );
    expect(rawCookieValue()).toBe(raw);
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    view.unmount();
    expect(rawCookieValue()).toBe(raw);
  });

  it("replaces an unreadable layout cookie with the readable account layout", async () => {
    const future = { version: 2, primary: ["chats"], more: [] };
    const raw = encodeURIComponent(JSON.stringify(future));
    document.cookie = `${NAV_LAYOUT_COOKIE}=${raw}; path=/`;
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: CUSTOM_LAYOUT }),
    );
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
  });

  it("keeps an unreadable layout cookie when the account has no layout", async () => {
    const future = { version: 2, primary: ["chats"], more: [] };
    const raw = encodeURIComponent(JSON.stringify(future));
    document.cookie = `${NAV_LAYOUT_COOKIE}=${raw}; path=/`;
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: null }),
    );
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    // null is not a readable account layout; the newer client's mirror stays.
    expect(rawCookieValue()).toBe(raw);
    view.unmount();
    // Device-only saves after unmount and subscriptions outside the workspace
    // must not replace the newer client's mirror with the derived default.
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          notification: { enabled: false },
        }),
      );
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(rawCookieValue()).toBe(raw);
    const unsubscribe = subscribe(() => undefined);
    unsubscribe();
    expect(rawCookieValue()).toBe(raw);
  });

  it("replaces an unreadable layout cookie on an explicit edit against an older Gateway", async () => {
    const future = { version: 2, primary: ["chats"], more: [] };
    const raw = encodeURIComponent(JSON.stringify(future));
    document.cookie = `${NAV_LAYOUT_COOKIE}=${raw}; path=/`;
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      // No nav_layout key: this Gateway predates the field and would 422.
      return Response.json({ notification_enabled: true, mode: null });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    // Even the read leaves the newer client's mirror alone.
    expect(rawCookieValue()).toBe(raw);
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(patches).toEqual([]);
  });

  it("keeps an unreadable cookie when a layout save does not change the layout", async () => {
    const future = { version: 2, primary: ["chats"], more: [] };
    const raw = encodeURIComponent(JSON.stringify(future));
    document.cookie = `${NAV_LAYOUT_COOKIE}=${raw}; path=/`;
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ notification_enabled: true, mode: null }),
    );
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(rawCookieValue()).toBe(raw);
    // Releasing a drag in place still calls the layout setter with an equal
    // layout; that is not an explicit edit and leaves the newer mirror alone.
    act(() => updateLocalSettings("navLayout", { ...CUSTOM_LAYOUT }));
    expect(rawCookieValue()).toBe(raw);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
  });

  it("repairs a readable layout cookie that disagrees with the server layout", async () => {
    let reads = 0;
    mocks.fetch.mockImplementation(async () => {
      reads += 1;
      return Response.json({ nav_layout: CUSTOM_LAYOUT });
    });
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    await waitFor(() => expect(reads).toBe(1));
    // Another tab or an older build leaves a readable but different mirror.
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
    act(() => {
      window.dispatchEvent(
        new StorageEvent("storage", { key: "deerflow.preferences.alice" }),
      );
    });
    await waitFor(() => expect(reads).toBe(2));
    await waitFor(() => expect(cookieLayout()).toEqual(CUSTOM_LAYOUT));
    view.unmount();
  });

  it("keeps the account layout cookie when the workspace unmounts", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: CUSTOM_LAYOUT }),
    );
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    view.unmount();
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
  });

  it("keeps the account layout cookie for device-only saves after unmount", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: CUSTOM_LAYOUT }),
    );
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    view.unmount();
    // Another tab writes the shared device key and cookie after this workspace
    // unmounted. The account mirror must be restored for the next server paint.
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          notification: { enabled: false },
        }),
      );
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    // A storage.clear event from another tab removes the shared key too; the
    // retained account layout still owns and repairs the cookie.
    act(() => {
      localStorage.clear();
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: null,
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    // A component outside the workspace subscribing must not replace it either.
    const unsubscribe = subscribe(() => undefined);
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    unsubscribe();
  });

  it("refreshes the retained account cookie when a sibling tab updates the same account cache after unmount", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: CUSTOM_LAYOUT }),
    );
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    view.unmount();

    // Tab B (same account) saves layout B and updates the confirmed cache and cookie.
    const updatedCache = JSON.stringify({ nav_layout: EDITED_LAYOUT });
    act(() => {
      localStorage.setItem("deerflow.preferences.v2.alice", updatedCache);
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.preferences.v2.alice",
          newValue: updatedCache,
          storageArea: localStorage,
        }),
      );
    });
    // Tab B then changes an unrelated device setting, triggering a shared storage event.
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          projectsDisplayMode: "grouped",
        }),
      );
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);

    // If Tab B later stores a future-version layout and cookie, an unrelated
    // device write must not replace that unreadable mirror with a stale v1 layout.
    const futureRaw = encodeURIComponent(
      JSON.stringify({ version: 2, primary: ["chats"], more: [] }),
    );
    const futureCache = JSON.stringify({ mode: "pro" });
    act(() => {
      localStorage.setItem("deerflow.preferences.v2.alice", futureCache);
      document.cookie = `${NAV_LAYOUT_COOKIE}=${futureRaw}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.preferences.v2.alice",
          newValue: futureCache,
          storageArea: localStorage,
        }),
      );
    });
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          projectsDisplayMode: "flat",
        }),
      );
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(rawCookieValue()).toBe(futureRaw);
  });

  it("refreshes the retained cookie when a mounted tab receives a cache update and unmounts before GET settles", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    let getCount = 0;
    let releaseSecondGet!: (response: Response) => void;
    mocks.fetch.mockImplementation(async () => {
      getCount += 1;
      if (getCount === 1) {
        return Response.json({ nav_layout: CUSTOM_LAYOUT });
      }
      return new Promise<Response>((resolve) => {
        releaseSecondGet = resolve;
      });
    });
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);

    // Tab B saves layout B and broadcasts the v2 cache update while Tab A is mounted.
    const updatedCache = JSON.stringify({ nav_layout: EDITED_LAYOUT });
    act(() => {
      localStorage.setItem("deerflow.preferences.v2.alice", updatedCache);
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.preferences.v2.alice",
          newValue: updatedCache,
          storageArea: localStorage,
        }),
      );
    });
    await waitFor(() => expect(getCount).toBe(2));

    // Tab A leaves the workspace before its second GET resolves.
    view.unmount();

    // Tab B then changes an unrelated device setting; Tab A must not restore layout A.
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          projectsDisplayMode: "grouped",
        }),
      );
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    releaseSecondGet(Response.json({ nav_layout: EDITED_LAYOUT }));
  });

  it("refreshes a held cookie after unmounting from unknown auth when the same account updates its cache", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };

    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    view.unmount();

    // Tab B (Alice) saves layout B and broadcasts the v2 cache update.
    const updatedCache = JSON.stringify({ nav_layout: EDITED_LAYOUT });
    act(() => {
      localStorage.setItem("deerflow.preferences.v2.alice", updatedCache);
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.preferences.v2.alice",
          newValue: updatedCache,
          storageArea: localStorage,
        }),
      );
    });
    // Tab B then changes an unrelated device setting.
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          projectsDisplayMode: "grouped",
        }),
      );
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
  });

  it("resumes cookie mirroring when the same account signs back in from another tab", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    const patches: unknown[] = [];
    let server: Record<string, unknown> = { nav_layout: CUSTOM_LAYOUT };
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        const patch = JSON.parse(init.body as string) as Record<
          string,
          unknown
        >;
        patches.push(patch);
        server = { ...server, ...patch };
        return new Response(null, { status: 204 });
      }
      return Response.json(server);
    });
    render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(localStorage.getItem("deerflow.settings.account-session")).toBe(
      "alice",
    );

    // Another tab signs out and resets the cookie, then signs the same account
    // back in while this tab stays mounted.
    act(() => {
      localStorage.removeItem("deerflow.settings.account-session");
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.settings.account-session",
          newValue: null,
          storageArea: localStorage,
        }),
      );
    });
    act(() => {
      localStorage.setItem("deerflow.settings.account-session", "alice");
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.settings.account-session",
          newValue: "alice",
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);

    // The reclaimed mirror also keeps following this tab's layout edits.
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
  });

  it("stops restoring the old account cookie after another tab switches accounts", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: CUSTOM_LAYOUT }),
    );
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    view.unmount();
    // Another tab switches to Bob and starts its own preferences session.
    act(() => {
      localStorage.setItem(
        "deerflow.preferences.bob",
        JSON.stringify({ nav_layout: EDITED_LAYOUT }),
      );
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      localStorage.setItem("deerflow.settings.account-session", "bob");
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.settings.account-session",
          newValue: "bob",
          storageArea: localStorage,
        }),
      );
    });
    // The detached Alice tab must not restore her mirror over Bob's session.
    const unsubscribe = subscribe(() => undefined);
    unsubscribe();
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          notification: { enabled: false },
        }),
      );
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
  });

  it("stops restoring the old account cookie after another tab signs out", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: CUSTOM_LAYOUT }),
    );
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    view.unmount();
    // Another tab signs out: it resets the cookie to the device layout and
    // clears the shared session marker.
    act(() => {
      localStorage.removeItem("deerflow.settings.account-session");
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.settings.account-session",
          newValue: null,
          storageArea: localStorage,
        }),
      );
    });
    const unsubscribe = subscribe(() => undefined);
    unsubscribe();
    expect(cookieLayout()).toEqual(OTHER_LAYOUT);
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          notification: { enabled: false },
        }),
      );
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(OTHER_LAYOUT);
  });

  it("does not clear another tab's session marker when a stale tab switches accounts", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: CUSTOM_LAYOUT }),
    );
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    // Another tab switches to Bob while this Alice tab is still mounted.
    act(() => {
      localStorage.setItem(
        "deerflow.preferences.bob",
        JSON.stringify({ nav_layout: EDITED_LAYOUT }),
      );
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      localStorage.setItem("deerflow.settings.account-session", "bob");
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.settings.account-session",
          newValue: "bob",
          storageArea: localStorage,
        }),
      );
    });
    // Alice's stale tab refreshes to Bob; Bob's GET is still pending.
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          release = resolve;
        }),
    );
    const removeItem = rs.spyOn(Storage.prototype, "removeItem");
    mocks.user = { id: "bob" };
    view.rerender(<Workspace />);
    const removedMarker = removeItem.mock.calls.some(
      ([key]) => key === "deerflow.settings.account-session",
    );
    removeItem.mockRestore();
    expect(removedMarker).toBe(false);
    expect(localStorage.getItem("deerflow.settings.account-session")).toBe(
      "bob",
    );
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    release(Response.json({ nav_layout: EDITED_LAYOUT }));
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    // The tab now owns Bob's mirror again and repairs a later device write.
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({ navLayout: OTHER_LAYOUT }),
      );
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
  });

  it.each([403, 409])(
    "releases the cookie mirror when preferences stop with %i",
    async (status) => {
      const patches: unknown[] = [];
      mocks.fetch.mockImplementation(
        async (_url: string, init: RequestInit) => {
          if (init.method === "PATCH") {
            patches.push(JSON.parse(init.body as string));
            return new Response(null, { status });
          }
          return Response.json({ nav_layout: CUSTOM_LAYOUT });
        },
      );
      render(<Workspace />);
      await waitFor(() =>
        expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
      );
      expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
      act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
      await waitFor(() =>
        expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
      );
      // The rejected session stops and falls back to the device snapshot.
      await waitFor(() =>
        expect(getBaseSettingsSnapshot().navLayout).toEqual(
          getLocalSettings().navLayout,
        ),
      );
      act(() => {
        localStorage.setItem(
          LOCAL_SETTINGS_KEY,
          JSON.stringify({
            navLayout: OTHER_LAYOUT,
            notification: { enabled: false },
          }),
        );
        document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
        window.dispatchEvent(
          new StorageEvent("storage", {
            key: LOCAL_SETTINGS_KEY,
            storageArea: localStorage,
          }),
        );
      });
      expect(cookieLayout()).toEqual(OTHER_LAYOUT);
      const unsubscribe = subscribe(() => undefined);
      unsubscribe();
      expect(cookieLayout()).toEqual(OTHER_LAYOUT);
    },
  );

  it("resets the layout cookie when the session signs out", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: CUSTOM_LAYOUT }),
    );
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    mocks.user = null as unknown as { id: string };
    view.rerender(<Workspace />);
    expect(cookieLayout()).toEqual(OTHER_LAYOUT);
  });

  it("resets the layout cookie when the query client closes under the boundary", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: CUSTOM_LAYOUT }),
    );
    function ScopedWorkspace() {
      const scope = !mocks.user ? null : mocks.user.id;
      return (
        <AuthQueryScopeContext.Provider value={scope}>
          <UserPreferencesBoundary>
            <QueryClientProvider>
              <Consumer />
            </QueryClientProvider>
          </UserPreferencesBoundary>
        </AuthQueryScopeContext.Provider>
      );
    }
    const view = render(<ScopedWorkspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    // The query client returns null for a confirmed logout and unmounts its
    // subtree; the boundary must stay mounted to reset the cookie mirror.
    mocks.user = null as unknown as { id: string };
    view.rerender(<ScopedWorkspace />);
    expect(cookieLayout()).toEqual(OTHER_LAYOUT);
  });

  it("keeps the account cookie and seed across a failed auth refresh", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: CUSTOM_LAYOUT }),
    );
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);

    // A transient refresh failure reports an unknown session, not a logout.
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    view.rerender(<Workspace />);
    expect(rawCookieValue()).toBe(encodeNavLayoutCookie(CUSTOM_LAYOUT));
    // Unknown auth is not a logout: the workspace stays mounted on the
    // account's layout instead of falling back to the device layout.
    expect(screen.getByRole("status")).toBeTruthy();
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);

    mocks.authKnown = true;
    mocks.user = { id: "alice" };
    view.rerender(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    // The session stayed alive through the transient failure, so recovery did
    // not restart the preference read.
    expect(mocks.fetch).toHaveBeenCalledTimes(1);
  });

  it("keeps the server-painted layout through an initial unknown-auth outage", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: EDITED_LAYOUT }),
    );
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    // The sidebar subscriber must not replace the server-painted cookie with
    // the device layout while auth is still unknown.
    expect(rawCookieValue()).toBe(encodeNavLayoutCookie(CUSTOM_LAYOUT));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    // Another device-local setting keeps the held account layout out of the
    // shared key and keeps it on screen.
    act(() => updateLocalSettings("notification", { enabled: false }));
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);

    // Auth recovers to the account: the account read takes over.
    mocks.authKnown = true;
    mocks.user = { id: "alice" };
    view.rerender(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
  });

  it("repairs the held account cookie after another tab overwrites the shared key and cookie", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);

    // Another tab saves its device layout into both the shared key and cookie.
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({ navLayout: EDITED_LAYOUT }),
      );
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);

    // An explicit edit during the hold owns the mirror, and a later shared
    // write still cannot replace it.
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({ navLayout: OTHER_LAYOUT }),
      );
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
  });

  it("does not re-hold the painted layout after an explicit edit during unknown auth", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    // A later boundary render while auth is still unknown must not put the
    // stale server-painted layout back over the user's edit.
    view.rerender(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    // The explicit edit stays in the cookie mirror, not the shared device key,
    // until auth decides whether it reaches the account.
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
  });

  it("pushes a layout edited during an initial unknown-auth outage once auth recovers", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const patches: unknown[] = [];
    let server: Record<string, unknown> = { nav_layout: null };
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        const patch = JSON.parse(init.body as string) as Record<
          string,
          unknown
        >;
        patches.push(patch);
        server = { ...server, ...patch };
        return new Response(null, { status: 204 });
      }
      return Response.json(server);
    });
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);

    mocks.authKnown = true;
    mocks.user = { id: "alice" };
    view.rerender(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    // The edit reached the account, so it never leaks into the device key.
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
  });

  it("pushes a layout edited during unknown auth without a painted cookie", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const patches: unknown[] = [];
    let server: Record<string, unknown> = { nav_layout: null };
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        const patch = JSON.parse(init.body as string) as Record<
          string,
          unknown
        >;
        patches.push(patch);
        server = { ...server, ...patch };
        return new Response(null, { status: 204 });
      }
      return Response.json(server);
    });
    const view = render(<Workspace />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);

    mocks.authKnown = true;
    mocks.user = { id: "alice" };
    view.rerender(<Workspace />);
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
  });

  it("keeps a restored unknown-auth edit through StrictMode effect replay", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout",
      JSON.stringify(EDITED_LAYOUT),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: CUSTOM_LAYOUT });
    });
    const view = render(
      <StrictMode>
        <Workspace initialNavLayout={EDITED_LAYOUT} />
      </StrictMode>,
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      JSON.parse(
        sessionStorage.getItem(
          "deerflow.preferences.unknown-auth.nav-layout",
        ) ?? "null",
      ),
    ).toEqual(EDITED_LAYOUT);

    mocks.authKnown = true;
    mocks.user = { id: "alice" };
    view.rerender(
      <StrictMode>
        <Workspace initialNavLayout={EDITED_LAYOUT} />
      </StrictMode>,
    );
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      sessionStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("replays a persisted unknown-auth edit once under StrictMode on an initially known load", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout",
      JSON.stringify(EDITED_LAYOUT),
    );
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout.owner",
      "alice",
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: null });
    });
    render(
      <StrictMode>
        <Workspace initialNavLayout={EDITED_LAYOUT} />
      </StrictMode>,
    );
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      localStorage.getItem("deerflow.preferences.alice.pending.nav-layout"),
    ).toBeNull();
    expect(
      sessionStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("replays an unknown-auth edit after a hard reload during the outage", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    const persisted = sessionStorage.getItem(
      "deerflow.preferences.unknown-auth.nav-layout",
    );
    expect(JSON.parse(persisted ?? "null")).toEqual(EDITED_LAYOUT);

    // A hard reload drops module memory without running unmount cleanup. In
    // the test, restore the pre-unmount session/device state after unmounting
    // so the next mount has to recover the edit from tab-local storage.
    view.unmount();
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout",
      persisted ?? "",
    );
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);

    const patches: unknown[] = [];
    let server: Record<string, unknown> = { nav_layout: CUSTOM_LAYOUT };
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        const patch = JSON.parse(init.body as string) as Record<
          string,
          unknown
        >;
        patches.push(patch);
        server = { ...server, ...patch };
        return new Response(null, { status: 204 });
      }
      return Response.json(server);
    });
    const reloaded = render(<Workspace initialNavLayout={EDITED_LAYOUT} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);

    mocks.authKnown = true;
    mocks.user = { id: "alice" };
    reloaded.rerender(<Workspace initialNavLayout={EDITED_LAYOUT} />);
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      sessionStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("consumes a persisted unknown-auth edit when a reload signs the account back in", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout",
      JSON.stringify(EDITED_LAYOUT),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: CUSTOM_LAYOUT });
    });
    render(<Workspace initialNavLayout={EDITED_LAYOUT} />);
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      sessionStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("keeps an unknown-auth edit in device storage when auth resolves to a logout", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    mocks.authKnown = true;
    view.rerender(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
  });

  it("keeps an unknown-auth edit pending when the workspace unmounts and sends it after recovery", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      JSON.parse(
        sessionStorage.getItem(
          "deerflow.preferences.unknown-auth.nav-layout",
        ) ?? "null",
      ),
    ).toEqual(EDITED_LAYOUT);

    view.unmount();
    // Unmounting must not claim the edit as a device layout or drop the
    // pending copy before the account can receive it.
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      JSON.parse(
        sessionStorage.getItem(
          "deerflow.preferences.unknown-auth.nav-layout",
        ) ?? "null",
      ),
    ).toEqual(EDITED_LAYOUT);

    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: null });
    });
    mocks.authKnown = true;
    mocks.user = { id: "alice" };
    render(<Workspace initialNavLayout={EDITED_LAYOUT} />);
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      sessionStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("keeps an unknown-auth edit after the tab closes and sends it on the next account load", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    expect(
      JSON.parse(
        localStorage.getItem("deerflow.preferences.unknown-auth.nav-layout") ??
          "null",
      ),
    ).toEqual(EDITED_LAYOUT);

    view.unmount();
    // Closing the tab drops tab storage; the durable copy and cookie still
    // carry the pending edit into the next account load.
    sessionStorage.clear();
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);

    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: null });
    });
    mocks.authKnown = true;
    mocks.user = { id: "alice" };
    render(<Workspace initialNavLayout={EDITED_LAYOUT} />);
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      sessionStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
    expect(
      localStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("keeps a durable unknown-auth edit on the device when the next load is signed out", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    view.unmount();
    sessionStorage.clear();

    mocks.authKnown = true;
    render(<Workspace initialNavLayout={EDITED_LAYOUT} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
    expect(
      localStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("keeps a durable unknown-auth edit pending when a signed-out commit cannot write device storage", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    view.unmount();
    sessionStorage.clear();
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);

    const restoreSetItem = overrideLocalStorageSetItem(() => {
      throw new DOMException("quota", "QuotaExceededError");
    });
    mocks.authKnown = true;
    try {
      const signedOut = render(<Workspace initialNavLayout={EDITED_LAYOUT} />);
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
      expect(cookieLayout()).toEqual(EDITED_LAYOUT);
      expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
      // The failed device write keeps the pending edit for a later retry
      // instead of dropping it and overwriting the cookie with stale storage.
      expect(
        JSON.parse(
          localStorage.getItem(
            "deerflow.preferences.unknown-auth.nav-layout",
          ) ?? "null",
        ),
      ).toEqual(EDITED_LAYOUT);
      signedOut.unmount();
    } finally {
      restoreSetItem();
    }

    render(<Workspace initialNavLayout={EDITED_LAYOUT} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
    expect(
      localStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("does not adopt a durable unknown-auth edit when its cookie is gone", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout",
      JSON.stringify(EDITED_LAYOUT),
    );
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: CUSTOM_LAYOUT });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(patches).toEqual([]);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      localStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("does not replay a durable unknown-auth edit after another session replaced the cookie", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout",
      JSON.stringify(EDITED_LAYOUT),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: CUSTOM_LAYOUT });
    });
    render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(patches).toEqual([]);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      localStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("keeps the held layout when a resolved thread context is present", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => resolveThreadContext("thread-1", { mode: "pro" }));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(getBaseSettingsSnapshot().context.mode).toEqual("pro");
  });

  it("releases the unknown-auth hold when the workspace unmounts", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    view.unmount();
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    // Route unmount keeps the server-painted account mirror owned, so a
    // device-only save outside the workspace must not replace the cookie.
    act(() => updateLocalSettings("notification", { enabled: false }));
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
  });

  it("does not hold a server-painted layout during server rendering", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const html = renderToString(
      <UserPreferencesBoundary initialNavLayout={CUSTOM_LAYOUT}>
        <span>workspace</span>
      </UserPreferencesBoundary>,
    );
    expect(html).toContain("workspace");
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
  });

  it("resets the server-painted cookie when unknown auth resolves to a logout", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    // Unknown auth is not a confirmed logout: the painted cookie and marker stay.
    expect(rawCookieValue()).toBe(encodeNavLayoutCookie(CUSTOM_LAYOUT));
    expect(localStorage.getItem("deerflow.settings.account-session")).toBe(
      "alice",
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    mocks.authKnown = true;
    view.rerender(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    expect(cookieLayout()).toEqual(OTHER_LAYOUT);
    expect(
      localStorage.getItem("deerflow.settings.account-session"),
    ).toBeNull();
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
  });

  it("keeps another tab's new session cookie when unknown auth resolves to logout after a session switch", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);

    // Another tab signs Alice out and signs Bob in during the outage.
    act(() => {
      localStorage.setItem("deerflow.settings.account-session", "bob");
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.settings.account-session",
          newValue: "bob",
          storageArea: localStorage,
        }),
      );
    });

    mocks.authKnown = true;
    view.rerender(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    expect(localStorage.getItem("deerflow.settings.account-session")).toBe(
      "bob",
    );
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
  });

  it("keeps an outage edit local instead of overwriting another account after a session switch", async () => {
    const bobLayout = {
      version: 1 as const,
      primary: ["chats"],
      more: ["agents"],
    };
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };

    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);

    // Another tab signs Alice out and signs Bob in.
    act(() => {
      localStorage.removeItem("deerflow.settings.account-session");
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.settings.account-session",
          newValue: null,
          storageArea: localStorage,
        }),
      );
      localStorage.setItem("deerflow.settings.account-session", "bob");
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(bobLayout)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.settings.account-session",
          newValue: "bob",
          storageArea: localStorage,
        }),
      );
    });

    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      expect(new Headers(init.headers).get("X-Expected-User-Id")).toBe("bob");
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: bobLayout });
    });

    // This tab recovers as Bob: Bob's GET wins and Alice's edit is kept local.
    mocks.authKnown = true;
    mocks.user = { id: "bob" };
    view.rerender(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(bobLayout),
    );
    expect(patches).toEqual([]);
    expect(cookieLayout()).toEqual(bobLayout);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
    expect(
      sessionStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
    expect(
      localStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it.each(["session", "durable"] as const)(
    "keeps a persisted %s outage edit local when a reload recovers under another account",
    async (copyKind) => {
      const bobLayout = {
        version: 1 as const,
        primary: ["chats"],
        more: ["agents"],
      };
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({ navLayout: OTHER_LAYOUT }),
      );
      localStorage.setItem("deerflow.settings.account-session", "alice");
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
      mocks.authKnown = false;
      mocks.user = null as unknown as { id: string };

      const first = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
      act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
      first.unmount();
      if (copyKind === "durable") {
        sessionStorage.clear();
      }
      localStorage.setItem("deerflow.settings.account-session", "bob");

      const patches: unknown[] = [];
      mocks.fetch.mockImplementation(
        async (_url: string, init: RequestInit) => {
          expect(new Headers(init.headers).get("X-Expected-User-Id")).toBe(
            "bob",
          );
          if (init.method === "PATCH") {
            patches.push(JSON.parse(init.body as string));
            return new Response(null, { status: 204 });
          }
          return Response.json({ nav_layout: bobLayout });
        },
      );

      mocks.authKnown = true;
      mocks.user = { id: "bob" };
      render(<Workspace initialNavLayout={EDITED_LAYOUT} />);
      await waitFor(() =>
        expect(getBaseSettingsSnapshot().navLayout).toEqual(bobLayout),
      );
      expect(patches).toEqual([]);
      expect(cookieLayout()).toEqual(bobLayout);
      expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
      expect(
        sessionStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
      ).toBeNull();
      expect(
        localStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
      ).toBeNull();
    },
  );

  it("restores signed-out cookie mirroring when another tab signs out during unknown auth", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };

    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));

    // Tab 2 signs Alice out and clears the shared account-session marker.
    act(() => {
      localStorage.removeItem("deerflow.settings.account-session");
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.settings.account-session",
          newValue: null,
          storageArea: localStorage,
        }),
      );
    });

    // Tab 1 confirms logout: the outage edit is committed locally and mirrored
    // to the cookie, and subsequent signed-out edits keep mirroring normally.
    mocks.authKnown = true;
    view.rerender(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);

    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
  });

  it("does not restore another account's outage edit when reloading during unknown auth", async () => {
    const bobLayout = {
      version: 1 as const,
      primary: ["chats"],
      more: ["agents"],
    };
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };

    const first = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    first.unmount();

    // Another tab switches the browser to Bob while this tab reloads still in unknown auth.
    localStorage.setItem("deerflow.settings.account-session", "bob");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(bobLayout)}; path=/`;

    const reloaded = render(<Workspace initialNavLayout={bobLayout} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(bobLayout);
    expect(cookieLayout()).toEqual(bobLayout);

    // An unrelated shared device settings event must not resurrect Alice's edit into Bob's cookie.
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          projectsDisplayMode: "grouped",
        }),
      );
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(getBaseSettingsSnapshot().navLayout).toEqual(bobLayout);
    expect(cookieLayout()).toEqual(bobLayout);

    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: bobLayout });
    });
    mocks.authKnown = true;
    mocks.user = { id: "bob" };
    reloaded.rerender(<Workspace initialNavLayout={bobLayout} />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(bobLayout),
    );
    expect(patches).toEqual([]);
    expect(cookieLayout()).toEqual(bobLayout);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
  });

  it("clears the previous account session marker when a reload with a persisted outage edit lands on logout", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };

    const first = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    first.unmount();

    // Simulate a hard reload landing directly on confirmed logout.
    mocks.authKnown = true;
    mocks.user = null as unknown as { id: string };
    render(<Workspace initialNavLayout={EDITED_LAYOUT} />);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(
      localStorage.getItem("deerflow.settings.account-session"),
    ).toBeNull();
  });

  it("does not leave an ownerless durable outage edit when localStorage hits quota mid-write", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };

    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    const restoreSetItem = overrideLocalStorageSetItem(
      (original, key, value) => {
        if (key === "deerflow.preferences.unknown-auth.nav-layout") {
          throw new DOMException("quota", "QuotaExceededError");
        }
        original(key, value);
      },
    );
    try {
      act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    } finally {
      restoreSetItem();
    }
    expect(
      localStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
    expect(
      localStorage.getItem(
        "deerflow.preferences.unknown-auth.nav-layout.owner",
      ),
    ).toBeNull();
    view.unmount();
  });

  it("keeps a legacy ownerless outage edit local when unknown auth resolves under another account", async () => {
    const bobLayout = {
      version: 1 as const,
      primary: ["chats"],
      more: ["agents"],
    };
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout",
      JSON.stringify(EDITED_LAYOUT),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };

    const view = render(<Workspace initialNavLayout={EDITED_LAYOUT} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);

    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: bobLayout });
    });

    // Auth resolves as Bob without a prior storage event: do not push to Bob
    // and do not drop the legacy edit; keep it in device storage.
    mocks.authKnown = true;
    mocks.user = { id: "bob" };
    view.rerender(<Workspace initialNavLayout={EDITED_LAYOUT} />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(bobLayout),
    );
    expect(patches).toEqual([]);
    expect(cookieLayout()).toEqual(bobLayout);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
    expect(
      sessionStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("does not reuse a pre-logout server layout for a later owner", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    mocks.authKnown = true;
    view.rerender(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
    expect(cookieLayout()).toEqual(OTHER_LAYOUT);

    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          release = resolve;
        }),
    );
    mocks.user = { id: "alice" };
    view.rerender(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    // The reset device layout is the pre-read paint, not the stale account
    // layout from before the logout.
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
    expect(cookieLayout()).toEqual(OTHER_LAYOUT);
    release(Response.json({ nav_layout: null }));
  });

  it("uses the account cache after a remount when the cookie is readable", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem(
      "deerflow.preferences.alice",
      JSON.stringify({ nav_layout: CUSTOM_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          release = resolve;
        }),
    );
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    // The readable cookie was written by this client, not painted by the
    // server, so it must not hide the cached account layout before the read.
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    release(Response.json({ nav_layout: CUSTOM_LAYOUT }));
  });

  it("replays a persisted layout edit over a read-only future layout", async () => {
    const future = { version: 2, primary: ["chats"], more: [] };
    sessionStorage.setItem(
      "deerflow.preferences.alice.pending",
      JSON.stringify({ nav_layout: CUSTOM_LAYOUT }),
    );
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: future });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: CUSTOM_LAYOUT }]),
    );
    await waitFor(() =>
      expect(
        JSON.parse(
          sessionStorage.getItem("deerflow.preferences.alice.pending") ?? "{}",
        ),
      ).toEqual({}),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    // The edit reached the account, so it must not leak into the shared key.
    expect(getLocalSettings().navLayout).toEqual(createDefaultNavLayout());
    expect(
      localStorage.getItem("deerflow.preferences.alice.pending.nav-layout"),
    ).toBeNull();
  });

  it("replays an unsent layout edit after its tab closes", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    const patches: unknown[] = [];
    let failPatch = true;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        const patch = JSON.parse(init.body as string) as unknown;
        patches.push(patch);
        if (failPatch) throw new TypeError("offline");
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: CUSTOM_LAYOUT });
    });
    const view = render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    expect(
      JSON.parse(
        localStorage.getItem("deerflow.preferences.alice.pending.nav-layout") ??
          "{}",
      ),
    ).toEqual({ nav_layout: EDITED_LAYOUT });
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    view.unmount();

    // Closing the tab destroys the session outbox; the per-account durable
    // slot must still replay the edit over the old account layout.
    sessionStorage.clear();
    failPatch = false;
    render(<Workspace />);
    await waitFor(() =>
      expect(patches).toEqual([
        { nav_layout: EDITED_LAYOUT },
        { nav_layout: EDITED_LAYOUT },
      ]),
    );
    await waitFor(() =>
      expect(sessionStorage.getItem("deerflow.preferences.alice.pending")).toBe(
        "{}",
      ),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    // Neither copy of the acknowledged edit leaks into the shared device key.
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      localStorage.getItem("deerflow.preferences.alice.pending.nav-layout"),
    ).toBeNull();
  });

  it("preserves a sibling tab's newer durable pending layout across unrelated edits", async () => {
    const durableKey = "deerflow.preferences.alice.pending.nav-layout";
    let releaseGet!: (response: Response) => void;
    mocks.fetch.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          releaseGet = resolve;
        }),
    );
    const view = render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));

    // Tab A saves layout A while its initial GET is still pending.
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    expect(JSON.parse(localStorage.getItem(durableKey) ?? "{}")).toEqual({
      nav_layout: CUSTOM_LAYOUT,
    });

    // Tab B saves newer layout B into the shared durable slot and closes.
    localStorage.setItem(
      durableKey,
      JSON.stringify({ nav_layout: EDITED_LAYOUT }),
    );

    // Tab A toggles notifications: rewriting its session outbox must not
    // overwrite Tab B's newer durable layout with Tab A's older layout A.
    act(() => updateLocalSettings("notification", { enabled: false }));
    expect(JSON.parse(localStorage.getItem(durableKey) ?? "{}")).toEqual({
      nav_layout: EDITED_LAYOUT,
    });
    view.unmount();

    // Closing Tab A clears session storage; reopening must replay layout B.
    sessionStorage.clear();
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: null });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(localStorage.getItem(durableKey)).toBeNull();
    releaseGet(Response.json({ nav_layout: null }));
  });

  it("replays a newer durable pending layout instead of a stale session outbox", async () => {
    const durableKey = "deerflow.preferences.alice.pending.nav-layout";
    const patches: unknown[] = [];
    sessionStorage.setItem(
      "deerflow.preferences.alice.pending",
      JSON.stringify({ nav_layout: CUSTOM_LAYOUT }),
    );
    localStorage.setItem(
      durableKey,
      JSON.stringify({ nav_layout: EDITED_LAYOUT }),
    );
    let releaseGet!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return new Promise<Response>((resolve) => {
        releaseGet = resolve;
      });
    });
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    expect(JSON.parse(localStorage.getItem(durableKey) ?? "{}")).toEqual({
      nav_layout: EDITED_LAYOUT,
    });
    releaseGet(Response.json({ nav_layout: null }));
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(localStorage.getItem(durableKey)).toBeNull();
  });

  it.each([
    [
      "future-version",
      JSON.stringify({
        nav_layout: { version: 2, primary: ["chats"], more: [] },
      }),
    ],
    [
      "malformed",
      JSON.stringify({ nav_layout: { version: 1, primary: "broken" } }),
    ],
    ["unparsable", "not-json"],
  ])(
    "keeps a foreign %s durable pending layout when this sync acknowledges its own edit",
    async (_name, foreign) => {
      const patches: unknown[] = [];
      let releasePatch!: () => void;
      mocks.fetch.mockImplementation(
        async (_url: string, init: RequestInit) => {
          if (init.method === "PATCH") {
            patches.push(JSON.parse(init.body as string));
            await new Promise<void>((resolve) => {
              releasePatch = resolve;
            });
            return new Response(null, { status: 204 });
          }
          return Response.json({ nav_layout: null });
        },
      );
      const view = render(<Workspace />);
      await waitFor(() =>
        expect(getBaseSettingsSnapshot().navLayout).toEqual(
          createDefaultNavLayout(),
        ),
      );
      act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
      await waitFor(() =>
        expect(patches).toEqual([{ nav_layout: CUSTOM_LAYOUT }]),
      );
      const durableKey = "deerflow.preferences.alice.pending.nav-layout";
      expect(localStorage.getItem(durableKey)).not.toBeNull();
      localStorage.setItem(durableKey, foreign);
      act(() => releasePatch());
      await waitFor(() =>
        expect(
          sessionStorage.getItem("deerflow.preferences.alice.pending"),
        ).toBe("{}"),
      );
      expect(localStorage.getItem(durableKey)).toBe(foreign);
      view.unmount();
    },
  );

  it("replays a persisted layout edit against a Gateway that accepts it", async () => {
    sessionStorage.setItem(
      "deerflow.preferences.alice.pending",
      JSON.stringify({ nav_layout: CUSTOM_LAYOUT }),
    );
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({
        nav_layout: { version: 1, primary: ["agents"], more: [] },
      });
    });
    render(<Workspace />);
    // Like every pending preference edit, the layout outlives the reload and
    // is sent after the read; the newer edit wins over the server's copy.
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: CUSTOM_LAYOUT }]),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
  });

  it("pushes an edit made before the first read instead of losing it", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    const patches: unknown[] = [];
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return new Promise<Response>((resolve) => {
        release = resolve;
      });
    });
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    // Before the read settles, the edit may still reach the account, so the
    // shared device key keeps its previous layout.
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    release(Response.json({ nav_layout: null }));
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: CUSTOM_LAYOUT }]),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
  });

  it("lets an explicit edit replace a future-version layout while blocking routine write-backs", async () => {
    const future = { version: 2, primary: ["chats"], more: [] };
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: future });
    });
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    await act(async () => {
      await Promise.resolve();
    });
    act(() => updateLocalSettings("notification", { enabled: false }));
    await waitFor(() =>
      expect(patches).toEqual([{ notification_enabled: false }]),
    );
    // A routine settings save leaves the unreadable account layout untouched.
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);

    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    await waitFor(() =>
      expect(patches).toEqual([
        { notification_enabled: false },
        { nav_layout: CUSTOM_LAYOUT },
      ]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    // The replacement reached the account and stayed out of the shared key.
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
  });

  it("replays a pre-read layout edit over a future-version account layout", async () => {
    const future = { version: 2, primary: ["chats"], more: [] };
    const patches: unknown[] = [];
    let hold = true;
    let release!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      if (hold) {
        hold = false;
        return new Promise<Response>((resolve) => {
          release = resolve;
        });
      }
      return Response.json({
        nav_layout: future,
        notification_enabled: true,
      });
    });
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    release(Response.json({ nav_layout: future, notification_enabled: true }));
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: CUSTOM_LAYOUT }]),
    );
    await waitFor(() =>
      expect(
        JSON.parse(
          sessionStorage.getItem("deerflow.preferences.alice.pending") ?? "{}",
        ),
      ).toEqual({}),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(createDefaultNavLayout());
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    act(() => updateLocalSettings("notification", { enabled: false }));
    await waitFor(() =>
      expect(patches).toEqual([
        { nav_layout: CUSTOM_LAYOUT },
        { notification_enabled: false },
      ]),
    );
  });

  it("does not expose the previous account's layout after a switch", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      const owner = new Headers(init.headers).get("X-Expected-User-Id");
      return Response.json({
        nav_layout:
          owner === "alice"
            ? { version: 1, primary: ["agents"], more: [] }
            : null,
      });
    });
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout.primary).toEqual(["agents"]),
    );
    mocks.user = { id: "bob" };
    view.rerender(<Workspace />);
    // Bob has no layout: the default menu, never Alice's account layout.
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    expect(cookieLayout()).toEqual(createDefaultNavLayout());
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
  });

  it("does not reuse the server-painted layout when returning to the first account", async () => {
    let aliceRequests = 0;
    let releaseAlice!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      const owner = new Headers(init.headers).get("X-Expected-User-Id");
      if (owner === "alice") {
        aliceRequests += 1;
        if (aliceRequests === 2) {
          return new Promise<Response>((resolve) => {
            releaseAlice = resolve;
          });
        }
      }
      return Response.json({ nav_layout: null });
    });
    const view = render(<Workspace initialNavLayout={OTHER_LAYOUT} />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    mocks.user = { id: "bob" };
    view.rerender(<Workspace initialNavLayout={OTHER_LAYOUT} />);
    await waitFor(() =>
      expect(
        mocks.fetch.mock.calls.some(
          ([, init]) =>
            new Headers(init.headers).get("X-Expected-User-Id") === "bob",
        ),
      ).toBe(true),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    mocks.user = { id: "alice" };
    view.rerender(<Workspace initialNavLayout={OTHER_LAYOUT} />);
    await waitFor(() => expect(aliceRequests).toBe(2));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(
      createDefaultNavLayout(),
    );
    releaseAlice(Response.json({ nav_layout: null }));
  });

  it("does not reuse the server-painted layout after signing out and back in", async () => {
    let aliceRequests = 0;
    let releaseAlice!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      const owner = new Headers(init.headers).get("X-Expected-User-Id");
      if (owner === "alice") {
        aliceRequests += 1;
        if (aliceRequests === 2) {
          return new Promise<Response>((resolve) => {
            releaseAlice = resolve;
          });
        }
      }
      return Response.json({ nav_layout: null });
    });
    const view = render(<Workspace initialNavLayout={OTHER_LAYOUT} />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    mocks.user = null as unknown as { id: string };
    view.rerender(<Workspace initialNavLayout={OTHER_LAYOUT} />);
    mocks.user = { id: "alice" };
    view.rerender(<Workspace initialNavLayout={OTHER_LAYOUT} />);
    await waitFor(() => expect(aliceRequests).toBe(2));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(
      createDefaultNavLayout(),
    );
    releaseAlice(Response.json({ nav_layout: null }));
  });

  it("keeps the account layout when another tab rewrites the shared key", async () => {
    const accountLayout = {
      version: 1 as const,
      primary: ["agents"],
      more: [],
    };
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: accountLayout }),
    );
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(accountLayout),
    );
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({ navLayout: CUSTOM_LAYOUT }),
      );
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(getBaseSettingsSnapshot().navLayout).toEqual(accountLayout);
    expect(cookieLayout()).toEqual(accountLayout);
  });

  it("keeps the new account's readable cookie when an outage edit stays local during a session switch", async () => {
    const bobLayout = {
      version: 1 as const,
      primary: ["chats"],
      more: ["agents"],
    };
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };

    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));

    // Another tab switches the browser from Alice to Bob and paints Bob's layout.
    act(() => {
      localStorage.setItem("deerflow.settings.account-session", "bob");
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(bobLayout)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.settings.account-session",
          newValue: "bob",
          storageArea: localStorage,
        }),
      );
    });

    let releaseGet!: (response: Response) => void;
    mocks.fetch.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          releaseGet = resolve;
        }),
    );
    mocks.authKnown = true;
    mocks.user = { id: "bob" };
    view.rerender(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));

    // Before Bob's GET resolves, Alice's local edit must not replace Bob's
    // readable server-painted cookie.
    expect(cookieLayout()).toEqual(bobLayout);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(bobLayout);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);

    releaseGet(Response.json({ nav_layout: bobLayout }));
    await waitFor(() => expect(cookieLayout()).toEqual(bobLayout));
  });

  it("does not carry a transient unknown-auth recovery edit to a later account", async () => {
    const bobLayout = {
      version: 1 as const,
      primary: ["chats"],
      more: ["agents"],
    };
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    mocks.fetch.mockImplementation(async () =>
      Response.json({ nav_layout: CUSTOM_LAYOUT }),
    );
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );

    // A transient auth refresh failure keeps the Alice workspace mounted.
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    view.rerender(<Workspace />);

    // A persisted edit appears during the transient failure, then auth recovers
    // to the same owner. Recovery must not leave it queued for a later owner.
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout",
      JSON.stringify(EDITED_LAYOUT),
    );
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout.owner",
      "alice",
    );
    mocks.authKnown = true;
    mocks.user = { id: "alice" };
    view.rerender(<Workspace />);

    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      expect(new Headers(init.headers).get("X-Expected-User-Id")).toBe("bob");
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: bobLayout });
    });
    mocks.user = { id: "bob" };
    view.rerender(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(bobLayout),
    );
    expect(patches).toEqual([]);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
  });

  it.each(["session", "durable"] as const)(
    "keeps a legacy ownerless %s outage edit local when a fresh reload signs in as another account",
    async (copyKind) => {
      const bobLayout = {
        version: 1 as const,
        primary: ["chats"],
        more: ["agents"],
      };
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({ navLayout: OTHER_LAYOUT }),
      );
      localStorage.setItem("deerflow.settings.account-session", "alice");
      if (copyKind === "session") {
        sessionStorage.setItem(
          "deerflow.preferences.unknown-auth.nav-layout",
          JSON.stringify(EDITED_LAYOUT),
        );
      } else {
        localStorage.setItem(
          "deerflow.preferences.unknown-auth.nav-layout",
          JSON.stringify(EDITED_LAYOUT),
        );
      }
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;

      const patches: unknown[] = [];
      mocks.fetch.mockImplementation(
        async (_url: string, init: RequestInit) => {
          expect(new Headers(init.headers).get("X-Expected-User-Id")).toBe(
            "bob",
          );
          if (init.method === "PATCH") {
            patches.push(JSON.parse(init.body as string));
            return new Response(null, { status: 204 });
          }
          return Response.json({ nav_layout: bobLayout });
        },
      );
      mocks.authKnown = true;
      mocks.user = { id: "bob" };
      render(<Workspace initialNavLayout={EDITED_LAYOUT} />);
      await waitFor(() =>
        expect(getBaseSettingsSnapshot().navLayout).toEqual(bobLayout),
      );
      expect(patches).toEqual([]);
      expect(cookieLayout()).toEqual(bobLayout);
      expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
    },
  );

  it("does not adopt a legacy session outage edit whose cookie was replaced", async () => {
    const bobLayout = {
      version: 1 as const,
      primary: ["chats"],
      more: ["agents"],
    };
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout",
      JSON.stringify(EDITED_LAYOUT),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(bobLayout)}; path=/`;
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: CUSTOM_LAYOUT });
    });
    mocks.authKnown = true;
    mocks.user = { id: "alice" };
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(patches).toEqual([]);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      sessionStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("adopts a legacy ownerless outage edit on a fresh load into the same account", async () => {
    const patches: unknown[] = [];
    let server: Record<string, unknown> = { nav_layout: null };
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout",
      JSON.stringify(EDITED_LAYOUT),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        const patch = JSON.parse(init.body as string) as Record<
          string,
          unknown
        >;
        patches.push(patch);
        server = { ...server, ...patch };
        return new Response(null, { status: 204 });
      }
      return Response.json(server);
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      sessionStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("prefers the account read over a sibling cache broadcast that arrived before it settled", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    let getCount = 0;
    let releaseSecondGet!: (response: Response) => void;
    mocks.fetch.mockImplementation(async () => {
      getCount += 1;
      if (getCount === 1) {
        return Response.json({ nav_layout: CUSTOM_LAYOUT });
      }
      return new Promise<Response>((resolve) => {
        releaseSecondGet = resolve;
      });
    });
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );

    const updatedCache = JSON.stringify({ nav_layout: EDITED_LAYOUT });
    act(() => {
      localStorage.setItem("deerflow.preferences.v2.alice", updatedCache);
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.preferences.v2.alice",
          newValue: updatedCache,
          storageArea: localStorage,
        }),
      );
    });
    await waitFor(() => expect(getCount).toBe(2));

    // The account read settles on the same layout as the current base, so the
    // earlier sibling broadcast must not survive to override the retained
    // mirror after unmount.
    releaseSecondGet(Response.json({ nav_layout: CUSTOM_LAYOUT }));
    await waitFor(() => expect(cookieLayout()).toEqual(CUSTOM_LAYOUT));
    view.unmount();

    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          projectsDisplayMode: "grouped",
        }),
      );
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
  });

  it("keeps a pending local layout mirror when a sibling updates the account cache before unmount", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    let releasePatch!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        return new Promise<Response>((resolve) => {
          releasePatch = resolve;
        });
      }
      return Response.json({ nav_layout: null });
    });
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    await waitFor(() => expect(releasePatch).toBeDefined());

    const updatedCache = JSON.stringify({ nav_layout: EDITED_LAYOUT });
    act(() => {
      localStorage.setItem("deerflow.preferences.v2.alice", updatedCache);
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.preferences.v2.alice",
          newValue: updatedCache,
          storageArea: localStorage,
        }),
      );
    });
    view.unmount();

    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          projectsDisplayMode: "grouped",
        }),
      );
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    releasePatch(new Response(null, { status: 204 }));
  });

  it("replays a sibling's durable pending layout instead of a persisted unknown-auth edit", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    const durableKey = "deerflow.preferences.alice.pending.nav-layout";
    const patches: unknown[] = [];
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout",
      JSON.stringify(CUSTOM_LAYOUT),
    );
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout.owner",
      "alice",
    );
    localStorage.setItem(
      durableKey,
      JSON.stringify({ nav_layout: EDITED_LAYOUT }),
    );
    let releaseGet!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return new Promise<Response>((resolve) => {
        releaseGet = resolve;
      });
    });
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    expect(JSON.parse(localStorage.getItem(durableKey) ?? "{}")).toEqual({
      nav_layout: EDITED_LAYOUT,
    });
    releaseGet(Response.json({ nav_layout: null }));
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(localStorage.getItem(durableKey)).toBeNull();
  });

  it("clears a stale sessionStorage unknown-auth pair when its owner write fails", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout",
      JSON.stringify(CUSTOM_LAYOUT),
    );
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout.owner",
      "alice",
    );

    const restoreSetItem = overrideSessionStorageSetItem(
      (original, key, value) => {
        if (key === "deerflow.preferences.unknown-auth.nav-layout.owner") {
          throw new DOMException("quota", "QuotaExceededError");
        }
        original(key, value);
      },
    );
    try {
      act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    } finally {
      restoreSetItem();
    }
    expect(
      sessionStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
    expect(
      sessionStorage.getItem(
        "deerflow.preferences.unknown-auth.nav-layout.owner",
      ),
    ).toBeNull();
    view.unmount();
  });

  it("refreshes a markerless held cookie after unmount when the same account cache updates", () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    view.unmount();

    const updatedCache = JSON.stringify({ nav_layout: EDITED_LAYOUT });
    act(() => {
      localStorage.setItem("deerflow.preferences.v2.alice", updatedCache);
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.preferences.v2.alice",
          newValue: updatedCache,
          storageArea: localStorage,
        }),
      );
    });
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          projectsDisplayMode: "grouped",
        }),
      );
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
  });

  it("lets a fresh outage edit replace a sibling's durable pending layout", async () => {
    const durableKey = "deerflow.preferences.alice.pending.nav-layout";
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem(
      durableKey,
      JSON.stringify({ nav_layout: CUSTOM_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    let releaseGet!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        return new Response(null, { status: 204 });
      }
      return new Promise<Response>((resolve) => {
        releaseGet = resolve;
      });
    });
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    mocks.authKnown = true;
    mocks.user = { id: "alice" };
    view.rerender(<Workspace initialNavLayout={EDITED_LAYOUT} />);
    await waitFor(() => expect(releaseGet).toBeDefined());
    // A fresh edit from this hold must replace the older sibling durable slot.
    expect(JSON.parse(localStorage.getItem(durableKey) ?? "{}")).toEqual({
      nav_layout: EDITED_LAYOUT,
    });
    view.unmount();
    releaseGet(Response.json({ nav_layout: null }));
  });

  it("keeps an in-flight sibling layout through an unrelated PATCH acknowledgement", async () => {
    let getCount = 0;
    let releasePatch!: (response: Response) => void;
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        const patch = JSON.parse(init.body as string);
        patches.push(patch);
        return new Promise<Response>((resolve) => {
          releasePatch = resolve;
        });
      }
      getCount += 1;
      if (getCount <= 2) {
        return Response.json({
          nav_layout: null,
          notification_enabled: true,
        });
      }
      return Response.json({
        nav_layout: EDITED_LAYOUT,
        notification_enabled: false,
      });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    act(() => updateLocalSettings("notification", { enabled: false }));
    await waitFor(() => expect(releasePatch).toBeDefined());
    const updatedCache = JSON.stringify({
      nav_layout: EDITED_LAYOUT,
      notification_enabled: true,
    });
    act(() => {
      localStorage.setItem("deerflow.preferences.v2.alice", updatedCache);
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.preferences.v2.alice",
          newValue: updatedCache,
          storageArea: localStorage,
        }),
      );
    });
    releasePatch(new Response(null, { status: 204 }));
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().notification.enabled).toBe(false),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    await waitFor(() => expect(getCount).toBeGreaterThanOrEqual(3));
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    const cached = JSON.parse(
      localStorage.getItem("deerflow.preferences.v2.alice") ?? "{}",
    ) as Record<string, unknown>;
    expect(cached.nav_layout).toEqual(EDITED_LAYOUT);
    expect(cached.notification_enabled).toBe(false);
  });

  it("keeps a sibling layout through repeated non-layout edits before the follow-up GET settles", async () => {
    let getCount = 0;
    let releasePatch!: (response: Response) => void;
    let releaseThirdGet!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        const patch = JSON.parse(init.body as string) as Record<
          string,
          unknown
        >;
        if (Object.hasOwn(patch, "notification_enabled")) {
          return new Promise<Response>((resolve) => {
            releasePatch = resolve;
          });
        }
        return new Response(null, { status: 204 });
      }
      getCount += 1;
      if (getCount <= 2) {
        return Response.json({
          nav_layout: null,
          notification_enabled: true,
        });
      }
      return new Promise<Response>((resolve) => {
        releaseThirdGet = resolve;
      });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    act(() => updateLocalSettings("notification", { enabled: false }));
    await waitFor(() => expect(releasePatch).toBeDefined());
    const updatedCache = JSON.stringify({
      nav_layout: EDITED_LAYOUT,
      notification_enabled: true,
    });
    act(() => {
      localStorage.setItem("deerflow.preferences.v2.alice", updatedCache);
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.preferences.v2.alice",
          newValue: updatedCache,
          storageArea: localStorage,
        }),
      );
    });
    releasePatch(new Response(null, { status: 204 }));
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    await waitFor(() => expect(getCount).toBe(3));
    act(() => updateLocalSettings("context", { mode: "pro" }));
    expect(getBaseSettingsSnapshot().context.mode).toBe("pro");
    expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT);
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    releaseThirdGet(
      Response.json({
        nav_layout: EDITED_LAYOUT,
        notification_enabled: false,
        mode: "pro",
      }),
    );
    await waitFor(() =>
      expect(sessionStorage.getItem("deerflow.preferences.alice.pending")).toBe(
        "{}",
      ),
    );
  });

  it("keeps a sibling cache layout through mounted device events and unmount before GET settles", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    let getCount = 0;
    let releaseSecondGet!: (response: Response) => void;
    mocks.fetch.mockImplementation(async () => {
      getCount += 1;
      if (getCount === 1) {
        return Response.json({ nav_layout: CUSTOM_LAYOUT });
      }
      return new Promise<Response>((resolve) => {
        releaseSecondGet = resolve;
      });
    });
    const view = render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    const updatedCache = JSON.stringify({ nav_layout: EDITED_LAYOUT });
    act(() => {
      localStorage.setItem("deerflow.preferences.v2.alice", updatedCache);
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.preferences.v2.alice",
          newValue: updatedCache,
          storageArea: localStorage,
        }),
      );
    });
    await waitFor(() => expect(getCount).toBe(2));
    act(() => {
      localStorage.setItem(
        LOCAL_SETTINGS_KEY,
        JSON.stringify({
          navLayout: OTHER_LAYOUT,
          projectsDisplayMode: "grouped",
        }),
      );
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: LOCAL_SETTINGS_KEY,
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    // The pending sibling layout is applied before unmount finishes, so an
    // externally overwritten cookie is repaired without waiting for GET.
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
    view.unmount();
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    releaseSecondGet(Response.json({ nav_layout: EDITED_LAYOUT }));
  });

  it("keeps a sibling layout when the same tab saves a device-local setting before GET settles", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    let getCount = 0;
    let releaseSecondGet!: (response: Response) => void;
    mocks.fetch.mockImplementation(async () => {
      getCount += 1;
      if (getCount === 1) {
        return Response.json({ nav_layout: CUSTOM_LAYOUT });
      }
      return new Promise<Response>((resolve) => {
        releaseSecondGet = resolve;
      });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    const updatedCache = JSON.stringify({ nav_layout: EDITED_LAYOUT });
    act(() => {
      localStorage.setItem("deerflow.preferences.v2.alice", updatedCache);
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.preferences.v2.alice",
          newValue: updatedCache,
          storageArea: localStorage,
        }),
      );
    });
    await waitFor(() => expect(getCount).toBe(2));
    act(() => updateLocalSettings("projectsDisplayMode", "grouped"));
    expect(getLocalSettings().projectsDisplayMode).toBe("grouped");
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    releaseSecondGet(Response.json({ nav_layout: EDITED_LAYOUT }));
  });

  it.each([403, 409])(
    "does not mirror the old account layout after a rejected request with pending sibling state (%i)",
    async (status) => {
      let getCount = 0;
      let releaseSecondGet!: (response: Response) => void;
      mocks.fetch.mockImplementation(async () => {
        getCount += 1;
        if (getCount === 1) {
          return Response.json({ nav_layout: CUSTOM_LAYOUT });
        }
        return new Promise<Response>((resolve) => {
          releaseSecondGet = resolve;
        });
      });
      render(<Workspace />);
      await waitFor(() =>
        expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
      );
      const updatedCache = JSON.stringify({ nav_layout: EDITED_LAYOUT });
      act(() => {
        localStorage.setItem("deerflow.preferences.v2.alice", updatedCache);
        document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
        window.dispatchEvent(
          new StorageEvent("storage", {
            key: "deerflow.preferences.v2.alice",
            newValue: updatedCache,
            storageArea: localStorage,
          }),
        );
      });
      await waitFor(() => expect(getCount).toBe(2));
      // Another tab has already switched the browser to Bob, but its session
      // storage event has not reached this tab yet.
      localStorage.setItem("deerflow.settings.account-session", "bob");
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
      await act(async () => {
        releaseSecondGet(new Response(null, { status }));
        for (let i = 0; i < 6; i += 1) await Promise.resolve();
      });
      expect(cookieLayout()).toEqual(OTHER_LAYOUT);
    },
  );

  it("drops a stale durable pending layout when a newer write fails and is later acknowledged", async () => {
    const durableKey = "deerflow.preferences.alice.pending.nav-layout";
    let releasePatch!: (response: Response) => void;
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        return new Promise<Response>((resolve) => {
          releasePatch = resolve;
        });
      }
      return Response.json({ nav_layout: null });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    localStorage.setItem(
      durableKey,
      JSON.stringify({ nav_layout: EDITED_LAYOUT }),
    );
    const restoreSetItem = overrideLocalStorageSetItem(
      (original, key, value) => {
        if (key === durableKey) {
          throw new DOMException("quota", "QuotaExceededError");
        }
        original(key, value);
      },
    );
    const restoreRemoveItem = overrideLocalStorageRemoveItem(
      (original, key) => {
        if (key === durableKey) {
          throw new DOMException("quota", "QuotaExceededError");
        }
        original(key);
      },
    );
    try {
      act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    } finally {
      restoreSetItem();
      restoreRemoveItem();
    }
    await waitFor(() => expect(releasePatch).toBeDefined());
    expect(JSON.parse(localStorage.getItem(durableKey) ?? "{}")).toEqual({
      nav_layout: EDITED_LAYOUT,
    });
    releasePatch(new Response(null, { status: 204 }));
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(localStorage.getItem(durableKey)).toBeNull();
  });

  it("removes a superseded durable pending layout when a newer write fails but removal succeeds", async () => {
    const durableKey = "deerflow.preferences.alice.pending.nav-layout";
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: null });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    localStorage.setItem(
      durableKey,
      JSON.stringify({ nav_layout: EDITED_LAYOUT }),
    );
    const restoreSetItem = overrideLocalStorageSetItem(
      (original, key, value) => {
        if (key === durableKey) {
          throw new DOMException("quota", "QuotaExceededError");
        }
        original(key, value);
      },
    );
    try {
      act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    } finally {
      restoreSetItem();
    }
    expect(localStorage.getItem(durableKey)).toBeNull();
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: CUSTOM_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    expect(localStorage.getItem(durableKey)).toBeNull();
  });

  it("keeps future-version fields in the confirmed cache through a partial patch acknowledgement", async () => {
    const futureLayout = { version: 2, primary: ["chats"], more: [] };
    const patches: unknown[] = [];
    localStorage.setItem(
      "deerflow.preferences.v2.alice",
      JSON.stringify({
        nav_layout: futureLayout,
        locale: "ja-JP",
        future_pref: "keep",
      }),
    );
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ notification_enabled: false });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().notification.enabled).toBe(false),
    );
    const cachedAfterRead = JSON.parse(
      localStorage.getItem("deerflow.preferences.v2.alice") ?? "{}",
    ) as Record<string, unknown>;
    expect(cachedAfterRead).toMatchObject({
      nav_layout: futureLayout,
      locale: "ja-JP",
      future_pref: "keep",
      notification_enabled: false,
    });
    act(() => updateLocalSettings("notification", { enabled: true }));
    await waitFor(() =>
      expect(patches).toEqual([{ notification_enabled: true }]),
    );
    await waitFor(() => {
      const cached = JSON.parse(
        localStorage.getItem("deerflow.preferences.v2.alice") ?? "{}",
      ) as Record<string, unknown>;
      expect(cached).toMatchObject({
        nav_layout: futureLayout,
        locale: "ja-JP",
        future_pref: "keep",
        notification_enabled: true,
      });
    });
  });

  it("does not overwrite a newer server layout fetched after nav_layout was rejected", async () => {
    let getCount = 0;
    const patches: unknown[] = [];
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        const patch = JSON.parse(init.body as string);
        patches.push(patch);
        if ("nav_layout" in patch) {
          return Response.json(
            {
              detail: [
                {
                  type: "extra_forbidden",
                  loc: ["body", "nav_layout"],
                  msg: "Extra inputs are not permitted",
                },
              ],
            },
            { status: 422 },
          );
        }
        return new Response(null, { status: 204 });
      }
      getCount += 1;
      if (getCount === 1) {
        return Response.json({
          nav_layout: CUSTOM_LAYOUT,
          notification_enabled: true,
        });
      }
      return Response.json({
        nav_layout: OTHER_LAYOUT,
        notification_enabled: true,
      });
    });
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT),
    );
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    await waitFor(() =>
      expect(patches).toContainEqual({ nav_layout: EDITED_LAYOUT }),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
    });
    await waitFor(() => expect(getCount).toBeGreaterThanOrEqual(2));
    await waitFor(() => {
      const cached = JSON.parse(
        localStorage.getItem("deerflow.preferences.v2.alice") ?? "{}",
      ) as Record<string, unknown>;
      expect(cached.nav_layout).toEqual(OTHER_LAYOUT);
    });
  });

  it("restores an unknown-auth edit when another tab signs out and back into the same account", async () => {
    const patches: unknown[] = [];
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    act(() => updateLocalSettings("navLayout", EDITED_LAYOUT));
    act(() => {
      localStorage.removeItem("deerflow.settings.account-session");
      document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(OTHER_LAYOUT)}; path=/`;
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.settings.account-session",
          newValue: null,
          storageArea: localStorage,
        }),
      );
      localStorage.setItem("deerflow.settings.account-session", "alice");
      window.dispatchEvent(
        new StorageEvent("storage", {
          key: "deerflow.settings.account-session",
          newValue: "alice",
          storageArea: localStorage,
        }),
      );
    });
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        patches.push(JSON.parse(init.body as string));
        return new Response(null, { status: 204 });
      }
      return Response.json({ nav_layout: null });
    });
    mocks.authKnown = true;
    mocks.user = { id: "alice" };
    view.rerender(<Workspace initialNavLayout={EDITED_LAYOUT} />);
    await waitFor(() =>
      expect(patches).toEqual([{ nav_layout: EDITED_LAYOUT }]),
    );
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(EDITED_LAYOUT),
    );
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(OTHER_LAYOUT);
    expect(
      sessionStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
    expect(
      localStorage.getItem("deerflow.preferences.unknown-auth.nav-layout"),
    ).toBeNull();
  });

  it("clears the stored session marker on a fresh signed-out load with a persisted outage edit", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ navLayout: OTHER_LAYOUT }),
    );
    localStorage.setItem("deerflow.settings.account-session", "alice");
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(EDITED_LAYOUT)}; path=/`;
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout",
      JSON.stringify(EDITED_LAYOUT),
    );
    sessionStorage.setItem(
      "deerflow.preferences.unknown-auth.nav-layout.owner",
      "alice",
    );

    rs.resetModules();
    const freshStore = await import("@/core/settings/store");
    const entry = freshStore.takeUnknownAuthNavLayoutEntry(true);
    expect(entry?.layout).toEqual(EDITED_LAYOUT);
    freshStore.releaseUnknownAuthNavLayout(entry?.layout);
    freshStore.resetNavLayoutCookie(entry?.owner);

    expect(
      localStorage.getItem("deerflow.settings.account-session"),
    ).toBeNull();
    expect(cookieLayout()).toEqual(EDITED_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(EDITED_LAYOUT);
  });
});

describe("authenticated workspace preferences", () => {
  it.each(["write", "remove", "clear"] as const)(
    "merges local-only settings on a cross-tab %s without changing account preferences",
    async (operation) => {
      const account = {
        notification_enabled: false,
        model_name: "account-model",
        mode: "pro",
        reasoning_effort: "high",
      };
      mocks.fetch.mockImplementation(async () => Response.json(account));
      render(<Workspace />);
      await screen.findByText("false:account-model:pro");
      act(() => {
        updateLocalSettings("projectsDisplayMode", "grouped");
        updateLocalSettings("tokenUsage", {
          headerTotal: false,
          inlineMode: "off",
        });
      });
      act(() => {
        if (operation === "write") {
          localStorage.setItem(
            LOCAL_SETTINGS_KEY,
            JSON.stringify({
              projectsDisplayMode: "flat",
              tokenUsage: { headerTotal: true, inlineMode: "per_turn" },
              notification: { enabled: true },
              context: {
                model_name: "legacy-model",
                mode: "flash",
                reasoning_effort: "low",
              },
            }),
          );
        } else if (operation === "remove") {
          localStorage.removeItem(LOCAL_SETTINGS_KEY);
        } else {
          localStorage.clear();
        }
        window.dispatchEvent(
          new StorageEvent("storage", {
            key: operation === "clear" ? null : LOCAL_SETTINGS_KEY,
            storageArea: localStorage,
          }),
        );
      });
      expect(getBaseSettingsSnapshot()).toMatchObject({
        projectsDisplayMode: "flat",
        tokenUsage: { headerTotal: true, inlineMode: "per_turn" },
        notification: { enabled: false },
        context: {
          model_name: "account-model",
          mode: "pro",
          reasoning_effort: "high",
        },
      });
      // A later unrelated write must not restore the stale display setting.
      act(() => updateLocalSettings("tokenUsage", { headerTotal: false }));
      expect(getLocalSettings().projectsDisplayMode).toBe("flat");
      await act(async () => {
        await Promise.resolve();
      });
      expect(
        mocks.fetch.mock.calls.every(([, init]) => init.method === "GET"),
      ).toBe(true);
      expect(
        sessionStorage.getItem("deerflow.preferences.alice.pending"),
      ).toBeNull();
    },
  );
  it("hydrates server HTML from the correct account cache without mismatches", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({ context: { model_name: "legacy-other-account" } }),
    );
    localStorage.setItem(
      "deerflow.preferences.alice",
      JSON.stringify({
        notification_enabled: false,
        model_name: "alice-cached",
      }),
    );
    mocks.fetch.mockImplementation(
      () => new Promise<Response>(() => undefined),
    );
    const container = document.createElement("div");
    container.innerHTML = renderToString(<Workspace />);
    expect(container.textContent).toBe("true:default:default");
    document.body.appendChild(container);
    const errors: unknown[] = [];
    let root!: Root;
    try {
      await act(async () => {
        root = hydrateRoot(container, <Workspace />, {
          onRecoverableError: (error) => {
            errors.push(error);
          },
        });
      });
      expect(container.textContent).toBe("false:alice-cached:default");
      expect(errors).toEqual([]);
    } finally {
      act(() => root.unmount());
      container.remove();
    }
  });
  it.each([false, true])(
    "keeps the account model available after automatic fallback (retired override: %s)",
    async (hasRetiredOverride) => {
      const threadId = `slow-hydration-${hasRetiredOverride}`;
      let finish!: (response: Response) => void;
      mocks.fetch.mockImplementation(
        () =>
          new Promise<Response>((resolve) => {
            finish = resolve;
          }),
      );
      render(<Workspace />);
      await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
      if (hasRetiredOverride) {
        act(() => selectThreadModel(threadId, "retired-model"));
      }
      act(() =>
        resolveThreadContext(threadId, {
          model_name: "fallback",
          mode: "pro",
        }),
      );
      expect(
        sessionStorage.getItem("deerflow.preferences.alice.pending"),
      ).toBeNull();
      expect(getThreadModelSnapshot(threadId)).toBeUndefined();
      expect(getSavedContextSnapshot().model_name).toBeUndefined();
      expect(getSavedContextSnapshot().mode).toBeUndefined();
      finish(Response.json({ model_name: "server-choice", mode: "ultra" }));
      await screen.findByText("true:server-choice:ultra");
      expect(getSavedContextSnapshot()).toMatchObject({
        model_name: "server-choice",
        mode: "ultra",
      });
      expect(mocks.fetch).toHaveBeenCalledTimes(1);
    },
  );
  it("restores server preferences after clearing browser storage and sends only edited fields", async () => {
    let server = {
      notification_enabled: false,
      model_name: "saved-model",
      mode: "pro",
    };
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      expect(new Headers(init.headers).get("X-Expected-User-Id")).toBe("alice");
      if (init.method === "PATCH") {
        expect(JSON.parse(init.body as string)).toEqual({
          notification_enabled: true,
        });
        server = { ...server, ...JSON.parse(init.body as string) };
        return new Response(null, { status: 204 });
      }
      return Response.json(server);
    });
    const view = render(<Workspace />);
    await screen.findByText("false:saved-model:pro");
    act(() => updateLocalSettings("notification", { enabled: true }));
    await waitFor(() => expect(server.notification_enabled).toBe(true));
    await waitFor(() =>
      expect(sessionStorage.getItem("deerflow.preferences.alice.pending")).toBe(
        "{}",
      ),
    );
    view.unmount();
    localStorage.clear();
    render(<Workspace />);
    await screen.findByText("true:saved-model:pro");
  });

  it("does not import legacy preferences or expose the previous account on a switch", async () => {
    localStorage.setItem(
      LOCAL_SETTINGS_KEY,
      JSON.stringify({
        notification: { enabled: false },
        context: { model_name: "legacy-secret" },
      }),
    );
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      expect(init.method).toBe("GET");
      const owner = new Headers(init.headers).get("X-Expected-User-Id");
      return Response.json(
        owner === "alice" ? { model_name: "alice-model" } : {},
      );
    });
    const view = render(<Workspace />);
    await screen.findByText("true:alice-model:default");
    mocks.user = { id: "bob" };
    view.rerender(<Workspace />);
    expect(screen.queryByText("true:alice-model:default")).toBeNull();
    await screen.findByText("true:default:default");
    expect(localStorage.getItem(LOCAL_SETTINGS_KEY)).toContain("legacy-secret");
  });

  it("retries failed initialization on reconnect and retains pending changes across reload", async () => {
    mocks.fetch.mockRejectedValue(new Error("offline"));
    const view = render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    act(() => updateLocalSettings("context", { mode: "ultra" }));
    expect(
      JSON.parse(sessionStorage.getItem("deerflow.preferences.alice.pending")!),
    ).toEqual({ mode: "ultra" });
    view.unmount();
    mocks.fetch.mockImplementation(async (_url: string, init: RequestInit) => {
      if (init.method === "PATCH") {
        expect(JSON.parse(init.body as string)).toEqual({ mode: "ultra" });
        return new Response(null, { status: 204 });
      }
      return Response.json({ model_name: "remote" });
    });
    render(<Workspace />);
    act(() => {
      window.dispatchEvent(new Event("online"));
    });
    await screen.findByText("true:remote:ultra");
    await waitFor(() =>
      expect(sessionStorage.getItem("deerflow.preferences.alice.pending")).toBe(
        "{}",
      ),
    );
  });

  it("does not write an unchanged cache back in response to a storage event", async () => {
    mocks.fetch.mockResolvedValue(Response.json({ mode: "pro" }));
    // Each HTTP request needs its own readable Response body.
    mocks.fetch.mockImplementation(async () => Response.json({ mode: "pro" }));
    render(<Workspace />);
    await screen.findByText("true:default:pro");
    const writes = rs.spyOn(Storage.prototype, "setItem");
    act(() => {
      window.dispatchEvent(
        new StorageEvent("storage", { key: "deerflow.preferences.alice" }),
      );
    });
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(2));
    expect(writes).not.toHaveBeenCalled();
    writes.mockRestore();
  });

  it("wakes on a legacy account cache storage event without rewriting the versioned cache", async () => {
    const legacyKey = "deerflow.preferences.alice";
    const versionedKey = "deerflow.preferences.v2.alice";
    localStorage.setItem(legacyKey, JSON.stringify({ mode: "pro" }));
    mocks.fetch.mockImplementation(async () =>
      Response.json({ mode: "pro", nav_layout: null }),
    );
    const versionedWrites: string[] = [];
    const restoreSetItem = overrideLocalStorageSetItem(
      (original, key, value) => {
        original(key, value);
        if (key === versionedKey) versionedWrites.push(value);
      },
    );
    const view = render(<Workspace />);
    try {
      await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(versionedWrites).toHaveLength(1));
      act(() => {
        window.dispatchEvent(
          new StorageEvent("storage", {
            key: legacyKey,
            newValue: JSON.stringify({ mode: "pro" }),
            storageArea: localStorage,
          }),
        );
      });
      await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(2));
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 20));
      });
      expect(mocks.fetch).toHaveBeenCalledTimes(2);
      expect(versionedWrites).toHaveLength(1);
    } finally {
      view.unmount();
      restoreSetItem();
    }
  });

  it("settles mixed-version tabs with separate confirmed caches", async () => {
    const legacyKey = "deerflow.preferences.alice";
    const versionedKey = "deerflow.preferences.v2.alice";
    const stableBody = () => ({ mode: "pro", nav_layout: null });
    const originalSetItem = window.localStorage.setItem.bind(
      window.localStorage,
    );
    const legacyCacheWrites: string[] = [];
    const versionedCacheWrites: string[] = [];
    let reads = 0;
    let legacyFlushing = false;
    type LegacyTab = {
      wake: () => Promise<void>;
      onStorage: (event: StorageEvent) => void;
    };
    const legacySave = (body: Record<string, unknown>) => {
      const withoutLayout = { ...body };
      delete withoutLayout.nav_layout;
      const serialized = JSON.stringify(parsePreferences(withoutLayout));
      if (localStorage.getItem(legacyKey) === serialized) return;
      originalSetItem(legacyKey, serialized);
      legacyCacheWrites.push(serialized);
      queueMicrotask(() => {
        window.dispatchEvent(
          new StorageEvent("storage", {
            key: legacyKey,
            newValue: serialized,
            storageArea: localStorage,
          }),
        );
      });
    };
    const respond = async () => {
      reads += 1;
      if (reads > 20) throw new Error("preference refresh loop");
      return Response.json(stableBody());
    };
    const legacyWake = async () => {
      if (legacyFlushing) return;
      legacyFlushing = true;
      try {
        const response = await respond();
        legacySave((await response.json()) as Record<string, unknown>);
      } catch {
        // A regression that loops is caught by the read count assertion below.
      } finally {
        legacyFlushing = false;
      }
    };
    const legacyTab: LegacyTab = {
      wake: legacyWake,
      onStorage: (event) => {
        if (event.key === legacyKey || event.key === null) {
          void legacyWake();
        }
      },
    };
    mocks.fetch.mockImplementation(() => respond());
    const restoreSetItem = overrideLocalStorageSetItem(
      (original, key, value) => {
        original(key, value);
        if (key === versionedKey) versionedCacheWrites.push(value);
        if (key === legacyKey) legacyCacheWrites.push(value);
        if (key === versionedKey || key === legacyKey) {
          queueMicrotask(() => {
            legacyTab.onStorage(
              new StorageEvent("storage", {
                key,
                newValue: value,
                storageArea: localStorage,
              }),
            );
          });
        }
      },
    );
    const view = render(<Workspace />);
    try {
      await waitFor(() => expect(versionedCacheWrites).toHaveLength(1));
      // An older tab loading the same stable response writes its legacy cache;
      // the new tab refreshes once and does not write an alternating cache.
      await act(async () => {
        await legacyTab.wake();
      });
      await waitFor(() => expect(reads).toBe(3));
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 20));
      });
      expect(reads).toBe(3);
      expect(versionedCacheWrites).toEqual([
        '{"mode":"pro","nav_layout":null}',
      ]);
      expect(legacyCacheWrites).toEqual(['{"mode":"pro"}']);
      expect(JSON.parse(localStorage.getItem(legacyKey)!)).toEqual({
        mode: "pro",
      });
      expect(JSON.parse(localStorage.getItem(versionedKey)!)).toEqual({
        mode: "pro",
        nav_layout: null,
      });
    } finally {
      view.unmount();
      restoreSetItem();
    }
  });

  it.each([
    ["null", null],
    ["custom", CUSTOM_LAYOUT],
  ] as const)(
    "drains cross-tab storage events when two clients hit old and new Gateway replicas (%s nav_layout)",
    async (_label, newReplicaNavLayout) => {
      const versionedKey = "deerflow.preferences.v2.alice";
      const storageListeners: ((event: StorageEvent) => void)[] = [];
      const originalAdd = window.addEventListener.bind(window);
      const originalRemove = window.removeEventListener.bind(window);
      const addSpy = rs.spyOn(window, "addEventListener").mockImplementation(((
        type: string,
        listener: EventListenerOrEventListenerObject,
        options?: boolean | AddEventListenerOptions,
      ) => {
        if (type === "storage" && typeof listener === "function") {
          storageListeners.push(listener as (event: StorageEvent) => void);
        }
        originalAdd(type, listener, options);
      }) as typeof window.addEventListener);
      const removeSpy = rs
        .spyOn(window, "removeEventListener")
        .mockImplementation(((
          type: string,
          listener: EventListenerOrEventListenerObject,
          options?: boolean | EventListenerOptions,
        ) => {
          if (type === "storage" && typeof listener === "function") {
            const index = storageListeners.indexOf(
              listener as (event: StorageEvent) => void,
            );
            if (index >= 0) storageListeners.splice(index, 1);
          }
          originalRemove(type, listener, options);
        }) as typeof window.removeEventListener);

      type QueuedEvent = {
        sender: "old" | "new";
        key: string;
        newValue: string;
      };
      const queue: QueuedEvent[] = [];
      let activeClient: "old" | "new" = "old";
      let reads = 0;
      let writes = 0;
      mocks.fetch.mockImplementation(async () => {
        reads += 1;
        if (reads > 12) throw new Error("rolling Gateway refresh loop");
        return Response.json(
          activeClient === "old"
            ? { mode: "pro" }
            : { mode: "pro", nav_layout: newReplicaNavLayout },
        );
      });
      const restoreSetItem = overrideLocalStorageSetItem(
        (original, key, value) => {
          original(key, value);
          if (key === versionedKey) {
            writes += 1;
            queue.push({ sender: activeClient, key, newValue: value });
          }
        },
      );

      let stopOld: (() => void) | undefined;
      let stopNew: (() => void) | undefined;
      try {
        const beforeOld = storageListeners.length;
        activeClient = "old";
        stopOld = startUserPreferences("alice");
        const oldListener = storageListeners[beforeOld]!;
        await waitFor(() => expect(reads).toBe(1));
        await act(async () => {
          await Promise.resolve();
        });

        const beforeNew = storageListeners.length;
        activeClient = "new";
        stopNew = startUserPreferences("alice");
        const newListener = storageListeners[beforeNew]!;
        await waitFor(() => expect(reads).toBe(2));
        await act(async () => {
          await Promise.resolve();
        });

        let delivered = 0;
        while (queue.length > 0 && delivered < 20) {
          const item = queue.shift()!;
          delivered += 1;
          const target = item.sender === "old" ? "new" : "old";
          activeClient = target;
          const listener = target === "old" ? oldListener : newListener;
          listener(
            new StorageEvent("storage", {
              key: item.key,
              newValue: item.newValue,
              storageArea: localStorage,
            }),
          );
          await act(async () => {
            await new Promise((resolve) => setTimeout(resolve, 10));
          });
        }

        expect(queue).toEqual([]);
        expect(delivered).toBeLessThan(12);
        expect(reads).toBeLessThanOrEqual(newReplicaNavLayout === null ? 2 : 4);
        expect(writes).toBeLessThanOrEqual(2);
      } finally {
        stopOld?.();
        stopNew?.();
        restoreSetItem();
        addSpy.mockRestore();
        removeSpy.mockRestore();
      }
    },
  );

  it("stops requests when another tab changes the authenticated account", async () => {
    sessionStorage.setItem(
      "deerflow.preferences.alice.pending",
      JSON.stringify({ mode: "ultra" }),
    );
    mocks.fetch.mockImplementation(
      async () => new Response(null, { status: 409 }),
    );
    render(<Workspace />);
    await waitFor(() => expect(mocks.fetch).toHaveBeenCalledTimes(1));
    await act(async () => {
      await Promise.resolve();
    });
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    expect(mocks.fetch).toHaveBeenCalledTimes(1);
    expect(
      sessionStorage.getItem("deerflow.preferences.alice.pending"),
    ).toContain("ultra");
  });
});
