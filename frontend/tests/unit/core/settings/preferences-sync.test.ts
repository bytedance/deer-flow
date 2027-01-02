import { describe, expect, it } from "@rstest/core";

import {
  PreferencesSync,
  type Preferences,
} from "@/core/settings/preferences-sync";

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

function setup(
  read: () => Promise<Preferences>,
  patch: (value: Preferences) => Promise<void>,
) {
  let visible: Preferences = {};
  let pending: Preferences = {};
  const sync = new PreferencesSync(
    {
      read,
      patch,
      apply: (value) => {
        visible = value;
      },
      savePending: (value) => {
        pending = value;
      },
    },
    {},
    {},
  );
  return { sync, visible: () => visible, pending: () => pending };
}

describe("account preference synchronization", () => {
  it("retries a failed bootstrap and preserves edits made while loading", async () => {
    let attempts = 0;
    const writes: Preferences[] = [];
    const state = setup(
      async () => {
        if (++attempts === 1) throw new Error("offline");
        return { mode: "pro", notification_enabled: true };
      },
      async (value) => {
        writes.push(value);
      },
    );
    await expect(state.sync.flush()).rejects.toThrow("offline");
    state.sync.edit({ notification_enabled: false });
    await state.sync.flush();
    expect(writes).toEqual([{ notification_enabled: false }]);
    expect(state.visible()).toEqual({
      mode: "pro",
      notification_enabled: false,
    });
    expect(state.pending()).toEqual({});
  });

  it("does not let an older acknowledgement erase a newer edit", async () => {
    const ack = deferred<void>();
    const writes: Preferences[] = [];
    const state = setup(
      async () => ({}),
      async (value) => {
        writes.push(value);
        if (writes.length === 1) await ack.promise;
      },
    );
    await state.sync.flush();
    state.sync.edit({ mode: "pro" });
    const flushing = state.sync.flush();
    await Promise.resolve();
    state.sync.edit({ mode: "flash" });
    ack.resolve();
    await flushing;
    expect(writes).toEqual([{ mode: "pro" }, { mode: "flash" }]);
    expect(state.visible().mode).toBe("flash");
    expect(state.pending()).toEqual({});
  });

  it("passes acknowledged fields to saveConfirmed so unrelated cache fields survive", async () => {
    const saved: { value: Preferences; sent?: Preferences }[] = [];
    const sync = new PreferencesSync(
      {
        read: async () => ({ notification_enabled: true, mode: "flash" }),
        patch: async () => undefined,
        apply: () => undefined,
        savePending: () => undefined,
        saveConfirmed: (value, sent) => {
          saved.push(sent === undefined ? { value } : { value, sent });
        },
      },
      {},
      { mode: "pro" },
    );
    await sync.flush();
    expect(saved).toEqual([
      { value: { notification_enabled: true, mode: "flash" } },
      {
        value: { notification_enabled: true, mode: "pro" },
        sent: { mode: "pro" },
      },
    ]);
  });

  it("ignores a late read after stopping an account", async () => {
    const read = deferred<Preferences>();
    const state = setup(
      () => read.promise,
      async () => undefined,
    );
    const loading = state.sync.flush();
    state.sync.stop();
    read.resolve({ model_name: "alice-only" });
    await loading;
    expect(state.visible()).toEqual({});
  });
});

describe("parsePreferences reasoning_effort", () => {
  it("accepts provider-specific effort tokens such as max", async () => {
    const { parsePreferences } =
      await import("@/core/settings/preferences-sync");
    expect(parsePreferences({ reasoning_effort: "max" })).toEqual({
      reasoning_effort: "max",
    });
    expect(parsePreferences({ reasoning_effort: "xhigh" })).toEqual({
      reasoning_effort: "xhigh",
    });
  });

  it("drops effort values that are not plain tokens", async () => {
    const { parsePreferences } =
      await import("@/core/settings/preferences-sync");
    expect(parsePreferences({ reasoning_effort: "Not Valid!" })).toEqual({});
    expect(parsePreferences({ reasoning_effort: 42 })).toEqual({});
  });
});

describe("parsePreferences locale", () => {
  it("keeps the two UI languages the Gateway accepts and drops others", async () => {
    const { parsePreferences } =
      await import("@/core/settings/preferences-sync");
    expect(parsePreferences({ locale: "zh-CN" })).toEqual({ locale: "zh-CN" });
    expect(parsePreferences({ locale: "en-US" })).toEqual({ locale: "en-US" });
    expect(parsePreferences({ locale: null })).toEqual({ locale: null });
    expect(parsePreferences({ locale: "fr-FR" })).toEqual({});
  });
});

describe("parsePreferences nav_layout", () => {
  it("keeps a saved layout and tolerates unknown keys and duplicates", async () => {
    const { parsePreferences } =
      await import("@/core/settings/preferences-sync");
    expect(
      parsePreferences({
        nav_layout: {
          version: 1,
          primary: ["search", "search", "entry-from-a-newer-version"],
          more: ["usage", "search"],
        },
      }),
    ).toEqual({
      nav_layout: {
        version: 1,
        primary: ["search", "entry-from-a-newer-version"],
        more: ["usage"],
      },
    });
  });

  it("keeps an explicit null distinct from an absent field", async () => {
    const { parsePreferences } =
      await import("@/core/settings/preferences-sync");
    expect(parsePreferences({ nav_layout: null })).toEqual({
      nav_layout: null,
    });
    expect(parsePreferences({})).toEqual({});
  });

  it("drops a malformed or future-version layout instead of failing the rest", async () => {
    const { parsePreferences } =
      await import("@/core/settings/preferences-sync");
    for (const layout of [
      "flat",
      { version: 2, primary: [], more: [] },
      { version: 1, primary: "search", more: [] },
      { version: 1, primary: [1], more: [] },
      { version: 1, primary: [] },
    ]) {
      expect(parsePreferences({ nav_layout: layout, mode: "pro" })).toEqual({
        mode: "pro",
      });
    }
  });

  it("drops a layout outside the Gateway's length and entry limits", async () => {
    const { parsePreferences } =
      await import("@/core/settings/preferences-sync");
    for (const layout of [
      {
        version: 1,
        primary: Array.from({ length: 51 }, (_, index) => `k${index}`),
        more: [],
      },
      { version: 1, primary: ["k".repeat(65)], more: [] },
      { version: 1, primary: [""], more: [] },
      { version: 1, primary: ["\ud800"], more: [] },
    ]) {
      expect(parsePreferences({ nav_layout: layout, mode: "pro" })).toEqual({
        mode: "pro",
      });
    }
  });

  it("measures key length in code points and rejects unknown keys", async () => {
    const { parsePreferences } =
      await import("@/core/settings/preferences-sync");
    const astralKey = "😀".repeat(64);
    expect(
      parsePreferences({
        nav_layout: { version: 1, primary: [astralKey], more: [] },
      }),
    ).toEqual({
      nav_layout: { version: 1, primary: [astralKey], more: [] },
    });
    expect(
      parsePreferences({
        nav_layout: { version: 1, primary: ["😀".repeat(65)], more: [] },
        mode: "pro",
      }),
    ).toEqual({ mode: "pro" });
    expect(
      parsePreferences({
        nav_layout: {
          version: 1,
          primary: ["chats"],
          more: [],
          extra: true,
        },
        mode: "pro",
      }),
    ).toEqual({ mode: "pro" });
  });
});

describe("PreferencesSync unsupported fields", () => {
  it("discards a persisted layout edit an older Gateway must not receive", async () => {
    const writes: Preferences[] = [];
    let visible: Preferences = {};
    let pending: Preferences = {
      nav_layout: { version: 1, primary: ["chats"], more: [] },
      mode: "pro",
    };
    const sync = new PreferencesSync(
      {
        read: async () => ({}),
        patch: async (value) => {
          writes.push(value);
        },
        apply: (value) => {
          visible = value;
        },
        savePending: (value) => {
          pending = value;
        },
      },
      {},
      pending,
    );
    sync.discardPending("nav_layout");
    expect(pending).toEqual({ mode: "pro" });
    await sync.flush();
    expect(writes).toEqual([{ mode: "pro" }]);
    expect(Object.hasOwn(visible, "nav_layout")).toBe(false);
  });

  it("drops a field the server rejected and still sends the remaining edits", async () => {
    const layout = { version: 1 as const, primary: ["chats"], more: [] };
    const rejection = new Error("unknown-field");
    const writes: Preferences[] = [];
    let visible: Preferences = {};
    let pending: Preferences = { nav_layout: layout, mode: "pro" };
    const sync = new PreferencesSync(
      {
        read: async () => ({}),
        rejectedField: (error, sent) =>
          error === rejection && Object.hasOwn(sent, "nav_layout")
            ? "nav_layout"
            : undefined,
        patch: async (value) => {
          writes.push(value);
          if (Object.hasOwn(value, "nav_layout")) throw rejection;
        },
        apply: (value) => {
          visible = value;
        },
        savePending: (value) => {
          pending = value;
        },
      },
      {},
      pending,
    );
    await sync.flush();
    expect(writes).toEqual([
      { nav_layout: layout, mode: "pro" },
      { mode: "pro" },
    ]);
    expect(pending).toEqual({});
    expect(visible).toEqual({ mode: "pro" });
  });

  it("leaves the outbox untouched when a rejection arrives after stop", async () => {
    const layout = { version: 1 as const, primary: ["chats"], more: [] };
    const rejection = new Error("unknown-field");
    let started!: () => void;
    let release!: () => void;
    const patchStarted = new Promise<void>((resolve) => {
      started = resolve;
    });
    const patchGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    let rejected = 0;
    let pending: Preferences = { nav_layout: layout };
    const saved: Preferences[] = [];
    const sync = new PreferencesSync(
      {
        read: async () => ({}),
        rejectedField: () => {
          rejected += 1;
          return "nav_layout";
        },
        patch: async () => {
          started();
          await patchGate;
          throw rejection;
        },
        apply: () => undefined,
        savePending: (value) => {
          pending = value;
          saved.push(value);
        },
      },
      {},
      pending,
    );
    const flushing = sync.flush();
    await patchStarted;
    sync.stop();
    release();
    await flushing;
    expect(rejected).toBe(0);
    expect(pending).toEqual({ nav_layout: layout });
    expect(saved).toEqual([]);
  });
});

describe("PreferencesSync read reconciliation", () => {
  it("runs afterRead against the freshly read copy, not the stale cache", async () => {
    const layout = { version: 1 as const, primary: ["chats"], more: [] };
    const applied: Preferences[] = [];
    let pending: Preferences = { nav_layout: layout };
    const sync = new PreferencesSync(
      {
        read: async () => ({ mode: "pro" }),
        afterRead: () => sync.discardPending("nav_layout"),
        patch: async () => undefined,
        apply: (value) => {
          applied.push(value);
        },
        savePending: (value) => {
          pending = value;
        },
      },
      { mode: "flash" },
      pending,
    );
    await sync.flush();
    expect(pending).toEqual({});
    // The constructor publishes the cached copy plus the outbox; every later
    // publish carries the fresh remote copy only.
    expect(applied[0]).toEqual({ mode: "flash", nav_layout: layout });
    for (const value of applied.slice(1)) {
      expect(value).toEqual({ mode: "pro" });
    }
  });
});
