import { getReasoningCapabilities } from "@/core/models/reasoning";
import type { Model } from "@/core/models/types";

import {
  DEFAULT_LOCAL_SETTINGS,
  LOCAL_SETTINGS_KEY,
  THREAD_MODEL_KEY_PREFIX,
  getLocalSettings,
  getThreadModelName,
  safeLocalStorage,
  saveLocalSettings,
  saveNavLayoutCookie,
  saveThreadModelName,
  type LocalSettings,
} from "./local";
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

let baseSettings: LocalSettings = DEFAULT_LOCAL_SETTINGS;
let accountModelName: string | undefined;
let browserModelName: string | undefined;
let baseSettingsLoaded = false;
let storageListenerRegistered = false;
let preferenceEdit:
  | ((before: LocalSettings, after: LocalSettings) => void)
  | undefined;

/** Activate only after the workspace has identified the account. */
export function activatePreferences(
  initial: Preferences,
  edit: (before: LocalSettings, after: LocalSettings) => void,
) {
  ensureBaseSettingsLoaded();
  preferenceEdit = edit;
  const apply = (value: Preferences) => {
    if (preferenceEdit !== edit) return;
    accountModelName = value.model_name ?? undefined;
    baseSettings = {
      ...baseSettings,
      notification: { enabled: value.notification_enabled ?? true },
      context: {
        ...baseSettings.context,
        model_name: accountModelName,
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
        apply({});
        preferenceEdit = undefined;
      }
    },
  };
}

function emitChange() {
  for (const listener of listeners) {
    listener();
  }
}

function persistLocalOnlySettings() {
  if (!preferenceEdit) {
    // An unrelated edit must not persist the active chat's automatic model.
    saveLocalSettings({
      ...baseSettings,
      context: { ...baseSettings.context, model_name: browserModelName },
    });
    return;
  }
  // Account preferences never leak back into the legacy shared-origin key.
  const legacy = getLocalSettings();
  saveLocalSettings({
    ...baseSettings,
    notification: legacy.notification,
    context: {
      ...baseSettings.context,
      model_name: legacy.context.model_name,
      mode: legacy.context.mode,
      reasoning_effort: legacy.context.reasoning_effort,
    },
  });
}

function ensureBaseSettingsLoaded() {
  if (baseSettingsLoaded || typeof window === "undefined") {
    return;
  }

  baseSettings = getLocalSettings();
  browserModelName = baseSettings.context.model_name;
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
  browserModelName = local.context.model_name;
  if (!preferenceEdit) return local;
  // Device-local fields still follow other tabs, including key removal and
  // storage.clear(). The legacy key must never replace account preferences.
  return {
    ...local,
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
    saveNavLayoutCookie(baseSettings.navLayout);
    threadModelNames.clear();
    threadEfforts.clear();
    emitChange();
    return;
  }

  if (event.key === LOCAL_SETTINGS_KEY) {
    baseSettings = readSharedSettings();
    saveNavLayoutCookie(baseSettings.navLayout);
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
  // existed still reaches the server on the next load.
  saveNavLayoutCookie(baseSettings.navLayout);
  listeners.add(listener);

  return () => {
    listeners.delete(listener);
  };
}

export function getBaseSettingsSnapshot(): LocalSettings {
  ensureBaseSettingsLoaded();
  return baseSettings;
}

/** The saved preference, before automatic model resolution or thread overrides. */
export function getSavedModelSnapshot(): string | undefined {
  ensureBaseSettingsLoaded();
  return preferenceEdit ? accountModelName : browserModelName;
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
  baseSettings = mergeSettingsSection(baseSettings, key, value);
  if (
    !preferenceEdit &&
    key === "context" &&
    Object.prototype.hasOwnProperty.call(value, "model_name")
  ) {
    browserModelName = baseSettings.context.model_name;
  }
  persistLocalOnlySettings();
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
        getThreadModelSnapshot(threadId) ?? baseSettings.context.model_name,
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
  baseSettings = mergeSettingsSection(baseSettings, "context", context);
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
