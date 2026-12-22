import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { useSyncExternalStore } from "react";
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
import {
  getSavedContextSnapshot,
  getBaseSettingsSnapshot,
  getThreadModelSnapshot,
  resolveThreadContext,
  selectThreadModel,
  subscribe,
  updateLocalSettings,
} from "@/core/settings/store";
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

  it("treats a malformed current-version layout as read-only", async () => {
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
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    act(() => updateLocalSettings("notification", { enabled: true }));
    await waitFor(() =>
      expect(patches).toEqual([{ notification_enabled: true }]),
    );
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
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
    render(<Workspace />);
    await waitFor(() =>
      expect(getBaseSettingsSnapshot().navLayout).toEqual(
        createDefaultNavLayout(),
      ),
    );
    // null is not a readable account layout; the newer client's mirror stays.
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
    // Another tab writes the shared device key after this workspace unmounted.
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
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    // A component outside the workspace subscribing must not replace it either.
    const unsubscribe = subscribe(() => undefined);
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    unsubscribe();
  });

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
    document.cookie = `${NAV_LAYOUT_COOKIE}=${encodeNavLayoutCookie(CUSTOM_LAYOUT)}; path=/`;
    mocks.authKnown = false;
    mocks.user = null as unknown as { id: string };
    const view = render(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    // Unknown auth is not a confirmed logout: the painted cookie stays.
    expect(rawCookieValue()).toBe(encodeNavLayoutCookie(CUSTOM_LAYOUT));
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    mocks.authKnown = true;
    view.rerender(<Workspace initialNavLayout={CUSTOM_LAYOUT} />);
    expect(cookieLayout()).toEqual(OTHER_LAYOUT);
    expect(getBaseSettingsSnapshot().navLayout).toEqual(OTHER_LAYOUT);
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

  it("keeps a persisted layout edit against a read-only future layout", async () => {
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
      expect(
        JSON.parse(
          sessionStorage.getItem("deerflow.preferences.alice.pending") ?? "{}",
        ),
      ).toEqual({}),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(patches).toEqual([]);
  });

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

  it("keeps a future-version layout read-only", async () => {
    const future = { version: 2, primary: ["chats"], more: [] };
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
    act(() => updateLocalSettings("navLayout", CUSTOM_LAYOUT));
    act(() => updateLocalSettings("notification", { enabled: false }));
    await waitFor(() =>
      expect(patches).toEqual([{ notification_enabled: false }]),
    );
  });

  it("keeps a pre-read layout edit when the account layout is unreadable", async () => {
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
      expect(
        JSON.parse(
          sessionStorage.getItem("deerflow.preferences.alice.pending") ?? "{}",
        ),
      ).toEqual({}),
    );
    expect(getBaseSettingsSnapshot().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(getLocalSettings().navLayout).toEqual(CUSTOM_LAYOUT);
    expect(cookieLayout()).toEqual(CUSTOM_LAYOUT);
    act(() => updateLocalSettings("notification", { enabled: false }));
    await waitFor(() =>
      expect(patches).toEqual([{ notification_enabled: false }]),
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
