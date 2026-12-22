import { getReasoningCapabilities } from "@/core/models/reasoning";
import type { Model } from "@/core/models/types";

import {
  DEFAULT_LOCAL_SETTINGS,
  LOCAL_SETTINGS_KEY,
  THREAD_MODEL_KEY_PREFIX,
  getLocalSettings,
  getNavLayoutCookie,
  getThreadModelName,
  hasNavLayoutCookie,
  safeLocalStorage,
  saveLocalSettingsBlob,
  saveNavLayoutCookie,
  saveThreadModelName,
  type LocalSettings,
} from "./local";
import {
  createDefaultNavLayout,
  sameNavLayout,
  type NavLayout,
} from "./nav-layout";
import type { Preferences } from "./preferences-sync";

type Listener = () => void;

export type LocalSettingsSetter = <K extends keyof LocalSettings>(
  key: K,
  value: Partial<LocalSettings[K]>,
) => void;

const listeners = new Set<Listener>();
const threadModelNames = new Map<string, string | undefined>();
const THREAD_EFFORT_KEY_PREFIX = "deerflow.thread-reasoning-effort.";
const threadEfforts = new Map<string, string | undefined>();

// Persist and sync only baseSettings. The active model can temporarily
// constrain the mode and effort in the snapshot used to submit a run.
let baseSettings: LocalSettings = DEFAULT_LOCAL_SETTINGS;
let resolvedSettings: LocalSettings | undefined;
let baseSettingsLoaded = false;
let storageListenerRegistered = false;
let preferenceEdit:
  | ((before: LocalSettings, after: LocalSettings) => void)
  | undefined;
// True while the activated account owns the layout (its preferences carry the
// nav_layout key). An older Gateway never sends the key, so the layout stays
// a device-local field and keeps persisting into the shared key.
let accountNavLayout = false;
// True after a read confirmed the Gateway or account cannot store the layout.
// Until then a pre-read edit may still land on the account and must not
// overwrite the shared device layout.
let deviceNavLayoutConfirmed = false;
// True while the cookie mirror holds an account layout, including after the
// workspace unmounts while the session stays signed in. Device-only saves
// outside an active session must not replace it.
let accountCookieOwned = false;
// Active from mount while the Gateway is unreachable and auth is unknown. The
// guard keeps initial device-local saves out of the account layout ownership
// path until auth resolves; a readable server-painted layout is held over the
// device layout in the active snapshot in the meantime.
let unknownAuthHold = false;
let heldServerNavLayout: NavLayout | undefined;
// An explicit layout edit made during that hold. It is shown and mirrored into
// the cookie, but kept out of the device key until auth resolves: a layout that
// reaches the account must not leak into the shared device key, and a layout
// that cannot reach it is written to the device key on logout/unmount.
let unknownAuthNavLayoutEdit: NavLayout | undefined;

/**
 * Mirrors a layout into the cookie the server renders from. The write is
 * skipped when the cookie already shows this layout, and a readable cookie
 * that disagrees is repaired. An unreadable (future-version) cookie survives
 * routine saves and is only replaced by an explicit layout edit or a readable
 * account layout.
 */
function mirrorNavLayoutCookie(
  layout: LocalSettings["navLayout"],
  replaceUnreadable = false,
) {
  const current = getNavLayoutCookie();
  if (current) {
    if (sameNavLayout(current, layout)) return;
  } else if (hasNavLayoutCookie() && !replaceUnreadable) {
    return;
  }
  saveNavLayoutCookie(layout);
}

/** Activate only after the workspace has identified the account. */
export function activatePreferences(
  initial: Preferences,
  edit: (before: LocalSettings, after: LocalSettings) => void,
) {
  ensureBaseSettingsLoaded();
  // The account session takes over from any server-layout hold and owns the
  // cookie/device ownership flags from here.
  unknownAuthHold = false;
  heldServerNavLayout = undefined;
  unknownAuthNavLayoutEdit = undefined;
  preferenceEdit = edit;
  deviceNavLayoutConfirmed = false;
  const apply = (value: Preferences) => {
    if (preferenceEdit !== edit) return;
    resolvedSettings = undefined;
    // An absent field (older Gateway, no cache yet) keeps the device layout;
    // an explicit null means the account has none and shows the default menu.
    accountNavLayout = Object.hasOwn(value, "nav_layout");
    accountCookieOwned = accountNavLayout;
    const previousNavLayout = baseSettings.navLayout;
    let navLayout = previousNavLayout;
    if (accountNavLayout) {
      const next = value.nav_layout ?? createDefaultNavLayout();
      if (!sameNavLayout(baseSettings.navLayout, next)) {
        navLayout = next;
      }
    } else {
      // The layout returned to device-local ownership (an older Gateway that
      // does not send the key, or a layout this client cannot parse). Drop any
      // cached account layout so the device key and cookie stay authoritative
      // instead of a stale account value being shown or saved into the device key.
      const device = getLocalSettings().navLayout;
      if (!sameNavLayout(baseSettings.navLayout, device)) {
        navLayout = device;
      }
    }
    // Mirror the layout for the server-rendered first paint. A readable
    // account layout replaces an unreadable (future-version) mirror, and
    // comparing the cookie value repairs one left by another tab or build.
    mirrorNavLayoutCookie(
      navLayout,
      accountNavLayout && value.nav_layout !== null,
    );
    baseSettings = {
      ...baseSettings,
      navLayout,
      notification: { enabled: value.notification_enabled ?? true },
      context: {
        ...baseSettings.context,
        model_name: value.model_name ?? undefined,
        mode: value.mode ?? undefined,
        reasoning_effort: value.reasoning_effort ?? undefined,
      },
    };
    emitChange();
  };
  apply(initial);
  return {
    apply,
    stop: () => {
      if (preferenceEdit === edit) {
        preferenceEdit = undefined;
        accountNavLayout = false;
        baseSettings = getLocalSettings();
        resolvedSettings = undefined;
        deviceNavLayoutConfirmed = false;
        emitChange();
      }
    },
  };
}

/**
 * A read confirmed the Gateway or account cannot store the layout, so edits
 * from now on belong in the shared device key.
 */
export function confirmDeviceNavLayout() {
  deviceNavLayoutConfirmed = true;
}

/**
 * Hold the layout the server painted from a readable account cookie while
 * authentication is unknown (an unreachable Gateway). The workspace is not
 * signed in yet, so without this the first sidebar subscription would treat
 * the readable cookie as stale and replace it with the device layout.
 */
export function holdUnknownAuthNavLayout(layout?: NavLayout) {
  if (preferenceEdit) return;
  ensureBaseSettingsLoaded();
  unknownAuthHold = true;
  heldServerNavLayout = layout;
  unknownAuthNavLayoutEdit = undefined;
  accountCookieOwned = layout !== undefined;
  // With a server-painted readable layout, show it over the device layout; with
  // none, keep showing this device's layout while auth is unknown.
  const shown = layout ?? getLocalSettings().navLayout;
  baseSettings = { ...baseSettings, navLayout: shown };
  if (resolvedSettings) {
    resolvedSettings = { ...resolvedSettings, navLayout: shown };
  }
}

/** Hand off a layout edited during an unknown-auth hold, if any. */
export function takeUnknownAuthNavLayoutEdit(): NavLayout | undefined {
  const edit = unknownAuthNavLayoutEdit;
  unknownAuthNavLayoutEdit = undefined;
  return edit;
}

/**
 * Stop holding the server-painted layout once auth resolves. Passing the
 * captured edit commits it to the device key when the edit cannot reach an
 * account (logout or workspace unmount during the outage).
 */
export function releaseUnknownAuthNavLayout(commitEdit?: NavLayout) {
  if (!unknownAuthHold && !commitEdit) return;
  const keepMirror = accountCookieOwned;
  unknownAuthHold = false;
  heldServerNavLayout = undefined;
  unknownAuthNavLayoutEdit = undefined;
  // A route unmount keeps a server-painted account mirror owned; logout and a
  // committed device edit transfer the cookie to the device layout.
  accountCookieOwned = commitEdit ? false : keepMirror;
  baseSettings = getLocalSettings();
  if (commitEdit) {
    baseSettings = { ...baseSettings, navLayout: commitEdit };
    saveLocalSettingsBlob(baseSettings);
  }
  resolvedSettings = undefined;
  emitChange();
}

/**
 * Reset the cookie mirror to this device's layout when the signed-in session
 * ends or switches accounts. A workspace unmount (route change) keeps the
 * account mirror for the next first paint, and an unreadable future-version
 * cookie is left for the newer client.
 */
export function resetNavLayoutCookie() {
  if (preferenceEdit) return;
  accountCookieOwned = false;
  mirrorNavLayoutCookie(getLocalSettings().navLayout);
}

function emitChange() {
  for (const listener of listeners) {
    listener();
  }
}

function persistLocalOnlySettings(layoutEdited: boolean) {
  if (!preferenceEdit) {
    if (unknownAuthHold) {
      // The held or edited layout belongs to the account, never to this device.
      // An explicit edit still owns the cookie mirror.
      saveLocalSettingsBlob({
        ...baseSettings,
        navLayout: getLocalSettings().navLayout,
      });
      if (layoutEdited) mirrorNavLayoutCookie(baseSettings.navLayout, true);
      return;
    }
    saveLocalSettingsBlob(baseSettings);
    if (!accountCookieOwned) {
      mirrorNavLayoutCookie(baseSettings.navLayout, layoutEdited);
    }
    return;
  }
  // Account preferences never leak back into the legacy shared-origin key.
  // Before the read settles, a layout edit may still land on the account, so
  // the shared key keeps the device layout until a read confirms otherwise.
  const legacy = getLocalSettings();
  saveLocalSettingsBlob({
    ...baseSettings,
    navLayout:
      accountNavLayout || !deviceNavLayoutConfirmed
        ? legacy.navLayout
        : baseSettings.navLayout,
    notification: legacy.notification,
    context: {
      ...baseSettings.context,
      model_name: legacy.context.model_name,
      mode: legacy.context.mode,
      reasoning_effort: legacy.context.reasoning_effort,
    },
  });
  // The cookie keeps mirroring the account's layout, not the legacy blob.
  // An explicit layout edit may replace an unreadable (future-version) cookie.
  mirrorNavLayoutCookie(baseSettings.navLayout, layoutEdited);
}

function ensureBaseSettingsLoaded() {
  if (baseSettingsLoaded || typeof window === "undefined") {
    return;
  }

  baseSettings = getLocalSettings();
  baseSettingsLoaded = true;
}

function ensureStorageListenerRegistered() {
  if (storageListenerRegistered || typeof window === "undefined") {
    return;
  }

  window.addEventListener("storage", handleStorage);
  storageListenerRegistered = true;
}

function mergeSettingsSection<K extends keyof LocalSettings>(
  settings: LocalSettings,
  key: K,
  value: Partial<LocalSettings[K]>,
): LocalSettings {
  const current = settings[key];
  if (
    current !== null &&
    typeof current === "object" &&
    value !== null &&
    typeof value === "object"
  ) {
    return {
      ...settings,
      [key]: {
        ...current,
        ...value,
      },
    } as LocalSettings;
  }
  return {
    ...settings,
    [key]: value,
  };
}

function readSharedSettings(): LocalSettings {
  const local = getLocalSettings();
  resolvedSettings = undefined;
  if (!preferenceEdit) return local;
  // Device-local fields still follow other tabs, including key removal and
  // storage.clear(). The legacy key must never replace account preferences.
  return {
    ...local,
    // Before the read confirms ownership, a pending layout edit and the
    // seeded layout must survive another tab saving device-local settings.
    navLayout:
      accountNavLayout || !deviceNavLayoutConfirmed
        ? baseSettings.navLayout
        : local.navLayout,
    notification: baseSettings.notification,
    context: {
      ...local.context,
      model_name: baseSettings.context.model_name,
      mode: baseSettings.context.mode,
      reasoning_effort: baseSettings.context.reasoning_effort,
    },
  };
}

function handleStorage(event: StorageEvent) {
  if (event.storageArea && event.storageArea !== localStorage) {
    return;
  }

  ensureBaseSettingsLoaded();

  if (event.key === null) {
    baseSettings = readSharedSettings();
    if (unknownAuthHold) {
      baseSettings = {
        ...baseSettings,
        navLayout:
          unknownAuthNavLayoutEdit ??
          heldServerNavLayout ??
          baseSettings.navLayout,
      };
    } else if (preferenceEdit || !accountCookieOwned) {
      mirrorNavLayoutCookie(baseSettings.navLayout);
    }
    threadModelNames.clear();
    threadEfforts.clear();
    emitChange();
    return;
  }

  if (event.key === LOCAL_SETTINGS_KEY) {
    baseSettings = readSharedSettings();
    if (unknownAuthHold) {
      baseSettings = {
        ...baseSettings,
        navLayout:
          unknownAuthNavLayoutEdit ??
          heldServerNavLayout ??
          baseSettings.navLayout,
      };
    } else if (preferenceEdit || !accountCookieOwned) {
      mirrorNavLayoutCookie(baseSettings.navLayout);
    }
    emitChange();
    return;
  }

  if (event.key.startsWith(THREAD_EFFORT_KEY_PREFIX)) {
    threadEfforts.delete(event.key.slice(THREAD_EFFORT_KEY_PREFIX.length));
    emitChange();
    return;
  }
  if (!event.key.startsWith(THREAD_MODEL_KEY_PREFIX)) {
    return;
  }

  const threadId = event.key.slice(THREAD_MODEL_KEY_PREFIX.length);
  threadModelNames.set(threadId, getThreadModelName(threadId));
  emitChange();
}

export function subscribe(listener: Listener): () => void {
  ensureBaseSettingsLoaded();
  ensureStorageListenerRegistered();
  // Write the cookie on first mount so a layout saved before the cookie
  // existed still reaches the server on the next load. While an account
  // preference session is waiting for its read, an existing cookie may be the
  // account layout the server just rendered; keep it until the read decides.
  // After the workspace unmounts, the account mirror stays owned until the
  // session ends, so device-only saves do not replace it. Without any account
  // session (static or auth-disabled mode) the local layout owns the cookie,
  // so a stale cookie is repaired as before.
  if (preferenceEdit) {
    if (!hasNavLayoutCookie()) mirrorNavLayoutCookie(baseSettings.navLayout);
  } else if (!accountCookieOwned) {
    mirrorNavLayoutCookie(baseSettings.navLayout);
  }
  listeners.add(listener);

  return () => {
    listeners.delete(listener);
  };
}

export function getBaseSettingsSnapshot(): LocalSettings {
  ensureBaseSettingsLoaded();
  return resolvedSettings ?? baseSettings;
}

/** The active account or browser preferences before model-specific limits. */
export function getSavedContextSnapshot(): LocalSettings["context"] {
  ensureBaseSettingsLoaded();
  return baseSettings.context;
}

export function getThreadModelSnapshot(threadId: string): string | undefined {
  ensureBaseSettingsLoaded();

  if (!threadModelNames.has(threadId)) {
    threadModelNames.set(threadId, getThreadModelName(threadId));
  }

  return threadModelNames.get(threadId);
}

type ThreadEffortChoice = { effort: string; modelName?: string };

function readThreadEffortChoice(
  threadId: string,
): ThreadEffortChoice | undefined {
  const value = threadEfforts.has(threadId)
    ? threadEfforts.get(threadId)
    : safeLocalStorage.getItem(THREAD_EFFORT_KEY_PREFIX + threadId);
  if (!value) return undefined;
  // Older clients stored the effort alone. Only a saved thread model can
  // identify its owner when returning from another chat.
  if (!value.startsWith("{"))
    return { effort: value, modelName: getThreadModelSnapshot(threadId) };
  try {
    const choice = JSON.parse(value) as Partial<ThreadEffortChoice>;
    if (
      typeof choice.effort === "string" &&
      typeof choice.modelName === "string"
    ) {
      return { effort: choice.effort, modelName: choice.modelName };
    }
  } catch {
    // Ignore a malformed browser entry.
  }
  return undefined;
}

export function getThreadEffortOverride(
  threadId?: string | null,
): string | undefined {
  return threadId ? readThreadEffortChoice(threadId)?.effort : undefined;
}

function rememberThreadEffortChoice(
  threadId: string,
  effort: string | undefined,
  modelName?: string,
) {
  const key = THREAD_EFFORT_KEY_PREFIX + threadId;
  const value =
    effort && modelName ? JSON.stringify({ effort, modelName }) : effort;
  const saved =
    value === undefined
      ? safeLocalStorage.removeItem(key)
      : safeLocalStorage.setItem(key, value);
  if (saved) threadEfforts.delete(threadId);
  else threadEfforts.set(threadId, value);
}

/** The shared context may still describe the chat we just left. */
export function reconcileThreadEffort(threadId: string, model: Model) {
  const choice = readThreadEffortChoice(threadId);
  if (!choice) return;
  const { effort, modelName } = choice;
  const options = getReasoningCapabilities(model).effort;
  const supported =
    options &&
    (options.values.includes(effort) || Object.hasOwn(options.aliases, effort));
  if ((modelName && modelName !== model.name) || !supported) {
    rememberThreadEffortChoice(threadId, undefined);
    emitChange();
  } else if (!modelName) {
    rememberThreadEffortChoice(threadId, effort, model.name);
  }
}

const applySettingsEdit: LocalSettingsSetter = (key, value) => {
  ensureBaseSettingsLoaded();
  ensureStorageListenerRegistered();

  const previous = baseSettings;
  const previousNavLayout = baseSettings.navLayout;
  baseSettings = mergeSettingsSection(baseSettings, key, value);
  if (resolvedSettings) {
    resolvedSettings = mergeSettingsSection(resolvedSettings, key, value);
  }
  // A same-value save is not an explicit layout edit: it must not replace an
  // unreadable (future-version) cookie mirror.
  const layoutEdited =
    key === "navLayout" &&
    !sameNavLayout(previousNavLayout, baseSettings.navLayout);
  if (layoutEdited && unknownAuthHold) {
    // An explicit edit takes over the screen and cookie mirror while the hold
    // stays active, so the device key keeps this device's layout until auth
    // resolves the edit's ownership.
    unknownAuthNavLayoutEdit = baseSettings.navLayout;
  }
  persistLocalOnlySettings(layoutEdited);
  preferenceEdit?.(previous, baseSettings);
};

export const updateLocalSettings: LocalSettingsSetter = (key, value) => {
  applySettingsEdit(key, value);
  emitChange();
};

/** Explicit conversation-only selection; never edits account/base preferences. */
export function selectThreadModel(threadId: string, modelName: string) {
  ensureBaseSettingsLoaded();
  ensureStorageListenerRegistered();
  if (
    !safeLocalStorage.setItem(
      `${THREAD_MODEL_KEY_PREFIX}${threadId}`,
      modelName,
    )
  ) {
    throw new Error("Unable to save the conversation model in this browser.");
  }
  rememberThreadEffortChoice(threadId, undefined);
  threadModelNames.set(threadId, modelName);
  emitChange();
}

export function updateThreadSettings<K extends keyof LocalSettings>(
  threadId: string,
  key: K,
  value: Partial<LocalSettings[K]>,
) {
  if (key === "context") {
    const edit = value as Partial<LocalSettings["context"]>;
    if ("mode" in edit || "model_name" in edit) {
      rememberThreadEffortChoice(threadId, undefined);
    } else if ("reasoning_effort" in edit) {
      // Capture the active model when the user picks the effort. An automatic
      // model must not become a saved conversation or account preference.
      rememberThreadEffortChoice(
        threadId,
        edit.reasoning_effort,
        getThreadModelSnapshot(threadId) ??
          getBaseSettingsSnapshot().context.model_name,
      );
    }
  }
  applySettingsEdit(key, value);

  if (
    key === "context" &&
    Object.prototype.hasOwnProperty.call(value, "model_name")
  ) {
    const contextValue = value as Partial<LocalSettings["context"]>;
    const threadModelName = contextValue.model_name;
    threadModelNames.set(threadId, threadModelName);
    saveThreadModelName(threadId, threadModelName);
  }

  emitChange();
}

/** A resolved fallback is run context, never a saved model choice. */
export function resolveThreadContext(
  threadId: string,
  context: Partial<LocalSettings["context"]>,
) {
  ensureBaseSettingsLoaded();
  ensureStorageListenerRegistered();
  resolvedSettings = mergeSettingsSection(baseSettings, "context", context);
  // A catalog fallback can replace a retired override for this render. Drop
  // the retired override so a later account response can still take precedence.
  const threadModelName = getThreadModelSnapshot(threadId);
  if (
    threadModelName &&
    "model_name" in context &&
    threadModelName !== context.model_name
  ) {
    threadModelNames.set(threadId, undefined);
    saveThreadModelName(threadId, undefined);
  }
  emitChange();
}
