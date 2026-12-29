import type { ReasoningEffortValue } from "@/core/models/reasoning";

import type { TokenUsageInlineMode } from "../messages/usage-model";
import type { AgentThreadContext } from "../threads";

import {
  NAV_LAYOUT_COOKIE,
  createDefaultNavLayout,
  encodeNavLayoutCookie,
  parseNavLayout,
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

export function saveLocalSettings(settings: LocalSettings) {
  if (!isBrowser()) {
    return;
  }
  safeLocalStorage.setItem(LOCAL_SETTINGS_KEY, JSON.stringify(settings));
  saveNavLayoutCookie(settings.navLayout);
}

let lastNavLayoutCookie: string | undefined;

/**
 * Mirrors the layout into the cookie the workspace layout reads on the server.
 * The write is skipped while the value is unchanged so unrelated settings
 * saves (model, token usage) do not touch the cookie jar.
 */
export function saveNavLayoutCookie(layout: NavLayout) {
  // Node tests stub `window` without a document, and the server never calls
  // this; only the browser can write cookies.
  if (!isBrowser() || typeof document === "undefined") {
    return;
  }
  const value = encodeNavLayoutCookie(layout);
  if (value === lastNavLayoutCookie) {
    return;
  }
  lastNavLayoutCookie = value;
  document.cookie = `${NAV_LAYOUT_COOKIE}=${value}; path=/; max-age=31536000; samesite=lax`;
}
