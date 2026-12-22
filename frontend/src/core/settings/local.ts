import type { ReasoningEffortValue } from "@/core/models/reasoning";

import type { TokenUsageInlineMode } from "../messages/usage-model";
import type { AgentThreadContext } from "../threads";

import {
  NAV_LAYOUT_COOKIE,
  createDefaultNavLayout,
  encodeNavLayoutCookie,
  parseNavLayout,
  parseNavLayoutCookie,
  type NavLayout,
} from "./nav-layout";

export const DEFAULT_LOCAL_SETTINGS: LocalSettings = {
  notification: {
    enabled: true,
  },
  projectsDisplayMode: "flat",
  navLayout: createDefaultNavLayout(),
  tokenUsage: {
    headerTotal: true,
    inlineMode: "per_turn",
  },
  context: {
    model_name: undefined,
    mode: undefined,
    reasoning_effort: undefined,
  },
};

export const LOCAL_SETTINGS_KEY = "deerflow.local-settings";
export const THREAD_MODEL_KEY_PREFIX = "deerflow.thread-model.";

function isBrowser(): boolean {
  return typeof window !== "undefined";
}

/**
 * Best-effort localStorage facade.
 *
 * Safari private mode, Firefox strict containers, some embedded WebViews, and
 * quotas already filled by sibling tabs throw ``SecurityError`` or
 * ``QuotaExceededError`` from ``getItem``/``setItem``. Without a guard those
 * exceptions bubble into React render handlers and break the composer /
 * settings panel. This wrapper traps every storage exception so callers can
 * always fall back to a sane default.
 */
export const safeLocalStorage = {
  getItem(key: string): string | null {
    if (!isBrowser()) return null;
    try {
      return window.localStorage.getItem(key);
    } catch {
      return null;
    }
  },
  setItem(key: string, value: string): boolean {
    if (!isBrowser()) return false;
    try {
      window.localStorage.setItem(key, value);
      return true;
    } catch {
      return false;
    }
  },
  removeItem(key: string): boolean {
    if (!isBrowser()) return false;
    try {
      window.localStorage.removeItem(key);
      return true;
    } catch {
      return false;
    }
  },
};

export interface LocalSettings {
  notification: {
    enabled: boolean;
  };
  projectsDisplayMode: "flat" | "grouped";
  navLayout: NavLayout;
  tokenUsage: {
    headerTotal: boolean;
    inlineMode: TokenUsageInlineMode;
  };
  context: Omit<
    AgentThreadContext,
    | "thread_id"
    | "is_plan_mode"
    | "thinking_enabled"
    | "subagent_enabled"
    | "model_name"
    | "reasoning_effort"
  > & {
    model_name?: string | undefined;
    tool_approval_mode?: "ask" | "auto" | "full";
    mode: "flash" | "thinking" | "pro" | "ultra" | undefined;
    reasoning_effort?: ReasoningEffortValue;
  };
}

function mergeLocalSettings(settings?: Partial<LocalSettings>): LocalSettings {
  return {
    ...DEFAULT_LOCAL_SETTINGS,
    context: {
      ...DEFAULT_LOCAL_SETTINGS.context,
      ...settings?.context,
    },
    tokenUsage: {
      ...DEFAULT_LOCAL_SETTINGS.tokenUsage,
      ...settings?.tokenUsage,
    },
    notification: {
      ...DEFAULT_LOCAL_SETTINGS.notification,
      ...settings?.notification,
    },
    projectsDisplayMode:
      settings?.projectsDisplayMode ??
      DEFAULT_LOCAL_SETTINGS.projectsDisplayMode,
    navLayout: parseNavLayout(settings?.navLayout),
  };
}

function getThreadModelStorageKey(threadId: string): string {
  return `${THREAD_MODEL_KEY_PREFIX}${threadId}`;
}

export function getThreadModelName(threadId: string): string | undefined {
  if (!isBrowser()) {
    return undefined;
  }
  return (
    safeLocalStorage.getItem(getThreadModelStorageKey(threadId)) ?? undefined
  );
}

export function saveThreadModelName(
  threadId: string,
  modelName: string | undefined,
) {
  if (!isBrowser()) {
    return;
  }
  const key = getThreadModelStorageKey(threadId);
  if (!modelName) {
    safeLocalStorage.removeItem(key);
    return;
  }
  safeLocalStorage.setItem(key, modelName);
}

export function applyThreadModelOverride(
  settings: LocalSettings,
  threadModelName: string | undefined,
): LocalSettings {
  if (!threadModelName) {
    return settings;
  }
  return {
    ...settings,
    context: {
      ...settings.context,
      model_name: threadModelName,
    },
  };
}

export function getLocalSettings(): LocalSettings {
  if (!isBrowser()) {
    return DEFAULT_LOCAL_SETTINGS;
  }
  const json = safeLocalStorage.getItem(LOCAL_SETTINGS_KEY);
  try {
    if (json) {
      const settings = JSON.parse(json) as Partial<LocalSettings>;
      return mergeLocalSettings(settings);
    }
  } catch {}
  return DEFAULT_LOCAL_SETTINGS;
}

/**
 * Writes the device-local blob without mirroring the layout cookie. A signed-in
 * session persists device-local fields through this path: the account's layout
 * lives in the account cache, and the cookie must keep showing it rather than
 * the legacy layout stored under the shared key.
 */
export function saveLocalSettingsBlob(settings: LocalSettings): boolean {
  if (!isBrowser()) {
    return false;
  }
  return safeLocalStorage.setItem(LOCAL_SETTINGS_KEY, JSON.stringify(settings));
}

export function saveLocalSettings(settings: LocalSettings) {
  if (!isBrowser()) {
    return;
  }
  saveLocalSettingsBlob(settings);
  saveNavLayoutCookie(settings.navLayout);
}

/** The layout currently mirrored in the cookie, if there is a readable one. */
export function getNavLayoutCookie(): NavLayout | undefined {
  if (!isBrowser() || typeof document === "undefined") {
    return undefined;
  }
  const entry = document.cookie
    .split("; ")
    .find((cookie) => cookie.startsWith(`${NAV_LAYOUT_COOKIE}=`));
  return parseNavLayoutCookie(entry?.slice(NAV_LAYOUT_COOKIE.length + 1));
}

/** True when a non-empty layout cookie exists, readable or not. */
export function hasNavLayoutCookie(): boolean {
  if (!isBrowser() || typeof document === "undefined") {
    return false;
  }
  return document.cookie
    .split("; ")
    .some(
      (cookie) =>
        cookie.startsWith(`${NAV_LAYOUT_COOKIE}=`) &&
        cookie.length > NAV_LAYOUT_COOKIE.length + 1,
    );
}

/**
 * True while a non-empty layout cookie exists but this client cannot read it
 * (a future-version mirror, for example). Explicit user edits and readable
 * account layouts replace it; routine saves leave it for the newer client.
 */
export function hasProtectedNavLayoutCookie(): boolean {
  return hasNavLayoutCookie() && !getNavLayoutCookie();
}

/**
 * Mirrors the layout into the cookie the workspace layout reads on the server.
 * The write is skipped while the cookie already holds this value so unrelated
 * settings saves (model, token usage) do not touch the cookie jar. The current
 * cookie is checked instead of a module-level cache so a cookie cleared
 * externally is restored.
 */
export function saveNavLayoutCookie(layout: NavLayout) {
  // Node tests stub `window` without a document, and the server never calls
  // this; only the browser can write cookies.
  if (!isBrowser() || typeof document === "undefined") {
    return;
  }
  const value = encodeNavLayoutCookie(layout);
  const entry = document.cookie
    .split("; ")
    .find((cookie) => cookie.startsWith(`${NAV_LAYOUT_COOKIE}=`));
  if (entry === `${NAV_LAYOUT_COOKIE}=${value}`) {
    return;
  }
  document.cookie = `${NAV_LAYOUT_COOKIE}=${value}; path=/; max-age=31536000; samesite=lax`;
}
