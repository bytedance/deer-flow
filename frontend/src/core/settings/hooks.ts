import { useCallback, useMemo, useSyncExternalStore } from "react";

import {
  DEFAULT_LOCAL_SETTINGS,
  applyThreadModelOverride,
  type LocalSettings,
} from "./local";
import type { NavLayout } from "./nav-layout";
import {
  getBaseSettingsSnapshot,
  getThreadModelSnapshot,
  subscribe,
  updateLocalSettings,
  updateThreadSettings,
  type LocalSettingsSetter,
} from "./store";

export function useLocalSettings(): [LocalSettings, LocalSettingsSetter] {
  const settings = useSyncExternalStore(
    subscribe,
    getBaseSettingsSnapshot,
    () => DEFAULT_LOCAL_SETTINGS,
  );

  const setSettings = useCallback<LocalSettingsSetter>((key, value) => {
    updateLocalSettings(key, value);
  }, []);

  return [settings, setSettings];
}

/**
 * Subscribes to the nav layout alone. The settings store also emits for the
 * thread model, reasoning effort and token usage; a selector keeps those
 * updates from re-rendering the sidebar and re-resolving the menu.
 *
 * `serverLayout` is the layout the workspace layout read from the cookie, so
 * the server HTML and the hydration pass render the saved order. After
 * hydration the localStorage snapshot takes over.
 */
export function useNavLayout(serverLayout?: NavLayout): NavLayout {
  return useSyncExternalStore(
    subscribe,
    () => getBaseSettingsSnapshot().navLayout,
    () => serverLayout ?? DEFAULT_LOCAL_SETTINGS.navLayout,
  );
}

export function useThreadSettings(
  threadId: string,
): [LocalSettings, LocalSettingsSetter] {
  const baseSettings = useSyncExternalStore(
    subscribe,
    getBaseSettingsSnapshot,
    () => DEFAULT_LOCAL_SETTINGS,
  );

  const threadModelName = useSyncExternalStore(
    subscribe,
    () => getThreadModelSnapshot(threadId),
    () => undefined,
  );

  const settings = useMemo(
    () => applyThreadModelOverride(baseSettings, threadModelName),
    [baseSettings, threadModelName],
  );

  const setSettings = useCallback<LocalSettingsSetter>(
    (key, value) => {
      updateThreadSettings(threadId, key, value);
    },
    [threadId],
  );

  return [settings, setSettings];
}
