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
import { parsePreferences, type Preferences } from "./preferences-sync";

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
// True when a device-owned layout edit could not be written to the shared
// device key (for example a full localStorage). Preference updates must keep
// the in-memory layout instead of reloading the stale stored value.
let deviceNavLayoutUnsaved = false;
// The device-storage layout that was on disk when an unsaved device layout
// replaced it. An unrelated storage event keeps it; a different incoming
// layout came from another tab's explicit edit and is adopted instead.
let deviceNavLayoutUnsavedBase: NavLayout | undefined;
// True while the cookie mirror holds an account layout, including after the
// workspace unmounts while the session stays signed in. Device-only saves
// outside an active session must not replace it.
let accountCookieOwned = false;
// The layout the owned cookie must keep showing. Retained after the workspace
// unmounts so a device-local save from another tab cannot replace it.
let ownedCookieNavLayout: NavLayout | undefined;
// Whether the owned mirror may replace an unreadable future-version cookie.
// An account's readable layout or an explicit edit can; the default layout
// derived from an account `nav_layout: null` must leave the newer mirror.
let ownedCookieReplacesUnreadable = false;
// The account whose cookie mirror this tab owns, and whether another tab has
// since started a different session. A sibling tab switching accounts or
// signing out takes over the shared cookie; a detached tab must stop restoring
// its old account's mirror over that newer session.
let accountOwnerId: string | undefined;
let accountSessionStale = false;
type SuspendedAccountCookie = {
  ownerId: string;
  owned: boolean;
  layout: NavLayout | undefined;
  replacesUnreadable: boolean;
};
// Set when another tab signs out or switches accounts. Re-entering the same
// account (logout then login again) lets this tab reclaim its cookie mirror.
let suspendedAccountCookie: SuspendedAccountCookie | undefined;
// Latest confirmed-cache cookie state broadcast by a sibling tab while this
// workspace was mounted. If this tab unmounts before its async GET finishes,
// `detach.stop()` applies it so a later device-settings event does not write
// the pre-update layout back into the cookie.
let pendingCrossTabCookieState: SuspendedAccountCookie | undefined;
// True while the active account's outbox holds an unacknowledged layout edit
// (including after the workspace unmounts). A sibling tab's cache broadcast
// must not replace the retained mirror until this tab's edit settles.
let localNavLayoutPending = false;
const ACCOUNT_SESSION_KEY = "deerflow.settings.account-session";
const PREFERENCES_KEY_PREFIX = "deerflow.preferences.";

function markAccountSession(ownerId: string | undefined) {
  if (ownerId) safeLocalStorage.setItem(ACCOUNT_SESSION_KEY, ownerId);
  else safeLocalStorage.removeItem(ACCOUNT_SESSION_KEY);
}
// Active from mount while the Gateway is unreachable and auth is unknown. The
// guard keeps initial device-local saves out of the account layout ownership
// path until auth resolves; a readable server-painted layout is held over the
// device layout in the active snapshot in the meantime.
let unknownAuthHold = false;
let heldServerNavLayout: NavLayout | undefined;
// The account session marker already present when an unknown-auth outage began,
// and whether another tab modified that marker during the outage. Tracking both
// distinguishes a pre-existing marker after a hard reload (which a confirmed
// logout must clear) from a session switch in another tab during the outage.
let unknownAuthSessionOwner: string | undefined;
let unknownAuthSessionChanged = false;
// An explicit layout edit made during that hold. It is shown and mirrored into
// the cookie, but kept out of the device key until auth resolves: a layout that
// reaches the account must not leak into the shared device key, and a layout
// that cannot reach it is written to the device key on logout or a signed-out
// reload. A route unmount keeps a durable pending copy for the next mount.
let unknownAuthNavLayoutEdit: NavLayout | undefined;
// Session marker associated with `unknownAuthNavLayoutEdit`: a user ID string
// when a marker existed, `null` when no marker existed, or `undefined` when
// restored from a legacy storage entry with no owner metadata.
let unknownAuthNavLayoutEditOwner: string | null | undefined;
const UNKNOWN_AUTH_NAV_LAYOUT_KEY =
  "deerflow.preferences.unknown-auth.nav-layout";
const UNKNOWN_AUTH_NAV_LAYOUT_OWNER_KEY =
  "deerflow.preferences.unknown-auth.nav-layout.owner";

function parsePersistedUnknownAuthNavLayout(
  stored: string | null,
): NavLayout | undefined {
  if (!stored) return undefined;
  try {
    const parsed = parsePreferences({
      nav_layout: JSON.parse(stored) as unknown,
    }).nav_layout;
    return parsed ?? undefined;
  } catch {
    return undefined;
  }
}

function decodeUnknownAuthNavLayoutOwner(
  raw: string | null,
): string | null | undefined {
  if (raw === null) return undefined;
  return raw === "" ? null : raw;
}

export type UnknownAuthNavLayoutEntry = {
  layout: NavLayout;
  owner: string | null | undefined;
};

function unknownAuthNavLayoutMirrorsCookie(layout: NavLayout): boolean {
  const cookie = getNavLayoutCookie();
  return cookie !== undefined && sameNavLayout(cookie, layout);
}

function readPersistedUnknownAuthNavLayoutEntry():
  | UnknownAuthNavLayoutEntry
  | undefined {
  if (typeof window === "undefined") return undefined;
  let sessionEdit: NavLayout | undefined;
  let sessionOwner: string | null | undefined;
  try {
    sessionEdit = parsePersistedUnknownAuthNavLayout(
      window.sessionStorage.getItem(UNKNOWN_AUTH_NAV_LAYOUT_KEY),
    );
    if (sessionEdit) {
      sessionOwner = decodeUnknownAuthNavLayoutOwner(
        window.sessionStorage.getItem(UNKNOWN_AUTH_NAV_LAYOUT_OWNER_KEY),
      );
    }
  } catch {}
  if (sessionEdit) {
    if (
      sessionOwner !== undefined ||
      unknownAuthNavLayoutMirrorsCookie(sessionEdit)
    ) {
      return { layout: sessionEdit, owner: sessionOwner };
    }
    // Legacy ownerless copy whose cookie another session already replaced:
    // it belongs to the superseded context and must not leak into a new one.
    try {
      window.sessionStorage.removeItem(UNKNOWN_AUTH_NAV_LAYOUT_KEY);
      window.sessionStorage.removeItem(UNKNOWN_AUTH_NAV_LAYOUT_OWNER_KEY);
    } catch {}
  }
  // A durable copy lets an outage edit survive closing the tab. Only adopt it
  // while the cookie still mirrors that edit: if another session replaced the
  // cookie first, the pending edit belongs to the superseded context.
  const durableEdit = parsePersistedUnknownAuthNavLayout(
    safeLocalStorage.getItem(UNKNOWN_AUTH_NAV_LAYOUT_KEY),
  );
  if (!durableEdit) return undefined;
  if (!unknownAuthNavLayoutMirrorsCookie(durableEdit)) {
    safeLocalStorage.removeItem(UNKNOWN_AUTH_NAV_LAYOUT_KEY);
    safeLocalStorage.removeItem(UNKNOWN_AUTH_NAV_LAYOUT_OWNER_KEY);
    return undefined;
  }
  const durableOwner = decodeUnknownAuthNavLayoutOwner(
    safeLocalStorage.getItem(UNKNOWN_AUTH_NAV_LAYOUT_OWNER_KEY),
  );
  return { layout: durableEdit, owner: durableOwner };
}

function isUnknownAuthEditForSession(
  owner: string | null | undefined,
  sessionOwner: string | undefined,
): boolean {
  if (typeof owner === "string") return owner === sessionOwner;
  if (owner === null) return sessionOwner === undefined;
  // Legacy ownerless entry: only accept it while no account-session marker
  // exists, or while this hold still owns the captured marker.
  const currentMarker =
    safeLocalStorage.getItem(ACCOUNT_SESSION_KEY) ?? undefined;
  if (currentMarker === undefined) return true;
  return unknownAuthHold && sessionOwner === currentMarker;
}

/**
 * A legacy entry has no owner metadata. Adopt it only when its cookie still
 * mirrors the edit and the browser is not clearly on an unverifiable session.
 */
function isLegacyUnknownAuthEditForAccount(
  layout: NavLayout,
  expectedOwner: string,
  currentMarker: string | undefined,
): boolean {
  if (!unknownAuthNavLayoutMirrorsCookie(layout)) return false;
  if (currentMarker === undefined) return true;
  // A fresh load signed into the edit's account (no prior hold) may still
  // adopt it; a session that changed to another account was already rejected
  // by the hold/session checks before reaching here.
  return currentMarker === expectedOwner;
}

function savePersistedUnknownAuthNavLayout(
  layout?: NavLayout,
  owner?: string | null,
) {
  if (typeof window === "undefined") return;
  if (layout) {
    const serialized = JSON.stringify(layout);
    const serializedOwner = owner ?? "";
    // Write owner metadata before the layout so a QuotaExceededError mid-write
    // can never leave a persisted layout without its session owner.
    try {
      window.sessionStorage.setItem(
        UNKNOWN_AUTH_NAV_LAYOUT_OWNER_KEY,
        serializedOwner,
      );
      window.sessionStorage.setItem(UNKNOWN_AUTH_NAV_LAYOUT_KEY, serialized);
    } catch {
      // Never leave a stale owner/layout pair from an earlier edit when any
      // part of this write fails (including the owner metadata write).
      try {
        window.sessionStorage.removeItem(UNKNOWN_AUTH_NAV_LAYOUT_KEY);
        window.sessionStorage.removeItem(UNKNOWN_AUTH_NAV_LAYOUT_OWNER_KEY);
      } catch {}
    }
    const durableOwnerWritten = safeLocalStorage.setItem(
      UNKNOWN_AUTH_NAV_LAYOUT_OWNER_KEY,
      serializedOwner,
    );
    if (
      !durableOwnerWritten ||
      !safeLocalStorage.setItem(UNKNOWN_AUTH_NAV_LAYOUT_KEY, serialized)
    ) {
      safeLocalStorage.removeItem(UNKNOWN_AUTH_NAV_LAYOUT_KEY);
      safeLocalStorage.removeItem(UNKNOWN_AUTH_NAV_LAYOUT_OWNER_KEY);
    }
  } else {
    try {
      window.sessionStorage.removeItem(UNKNOWN_AUTH_NAV_LAYOUT_KEY);
      window.sessionStorage.removeItem(UNKNOWN_AUTH_NAV_LAYOUT_OWNER_KEY);
    } catch {}
    safeLocalStorage.removeItem(UNKNOWN_AUTH_NAV_LAYOUT_KEY);
    safeLocalStorage.removeItem(UNKNOWN_AUTH_NAV_LAYOUT_OWNER_KEY);
  }
}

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
function activePendingCrossTabCookieState():
  | SuspendedAccountCookie
  | undefined {
  return pendingCrossTabCookieState &&
    !localNavLayoutPending &&
    !accountSessionStale &&
    pendingCrossTabCookieState.ownerId === accountOwnerId
    ? pendingCrossTabCookieState
    : undefined;
}

export function activatePreferences(
  initial: Preferences,
  edit: (before: LocalSettings, after: LocalSettings) => void,
  ownerId?: string,
  pendingNavLayout = false,
) {
  ensureBaseSettingsLoaded();
  // The account session takes over from any server-layout hold and owns the
  // cookie/device ownership flags from here.
  unknownAuthHold = false;
  heldServerNavLayout = undefined;
  unknownAuthNavLayoutEdit = undefined;
  unknownAuthNavLayoutEditOwner = undefined;
  unknownAuthSessionOwner = undefined;
  unknownAuthSessionChanged = false;
  accountOwnerId = ownerId;
  accountSessionStale = false;
  suspendedAccountCookie = undefined;
  pendingCrossTabCookieState = undefined;
  localNavLayoutPending = pendingNavLayout;
  if (ownerId !== undefined) markAccountSession(ownerId);
  preferenceEdit = edit;
  deviceNavLayoutConfirmed = false;
  let deviceNavLayoutLoaded = false;
  const apply = (value: Preferences) => {
    if (preferenceEdit !== edit) return;
    resolvedSettings = undefined;
    // An absent field (older Gateway, no cache yet) keeps the device layout;
    // an explicit null means the account has none and shows the default menu.
    const previousAccountNavLayout = accountNavLayout;
    const nextAccountNavLayout = Object.hasOwn(value, "nav_layout");
    if (!accountSessionStale) accountCookieOwned = nextAccountNavLayout;
    const pendingCrossTab = activePendingCrossTabCookieState();
    const previousNavLayout = baseSettings.navLayout;
    let navLayout = previousNavLayout;
    let pendingLayoutReplacesUnreadable: boolean | undefined;
    if (nextAccountNavLayout) {
      let next = value.nav_layout ?? createDefaultNavLayout();
      if (pendingCrossTab?.owned && pendingCrossTab.layout) {
        // An unrelated PATCH acknowledgement or a repeated publish can carry
        // the layout from before a sibling tab updated the confirmed cache
        // while a request was in flight. Keep the sibling layout until a
        // fresh read clears the pending cache state instead of rolling back.
        pendingLayoutReplacesUnreadable = pendingCrossTab.replacesUnreadable;
        if (!sameNavLayout(next, pendingCrossTab.layout)) {
          next = pendingCrossTab.layout;
        }
      }
      if (!sameNavLayout(baseSettings.navLayout, next)) {
        navLayout = next;
        if (pendingLayoutReplacesUnreadable === undefined) {
          pendingCrossTabCookieState = undefined;
        }
      }
      accountNavLayout = true;
      deviceNavLayoutLoaded = false;
      clearDeviceNavLayoutUnsaved();
    } else {
      // The layout returned to device-local ownership (an older Gateway that
      // does not send the key, or a layout this client cannot parse). Load the
      // shared device layout on activation and when ownership moves back from
      // the account. Later preference publishes (for example a notification
      // update) keep the device-owned layout already in memory: its last
      // write may have failed because local storage is full.
      const loadDeviceLayout =
        !deviceNavLayoutLoaded || previousAccountNavLayout;
      if (loadDeviceLayout && !deviceNavLayoutUnsaved) {
        const device = getLocalSettings().navLayout;
        if (!sameNavLayout(baseSettings.navLayout, device)) {
          navLayout = device;
        }
      }
      accountNavLayout = false;
      deviceNavLayoutLoaded = true;
    }
    if (!accountSessionStale) {
      ownedCookieNavLayout = accountCookieOwned ? navLayout : undefined;
      ownedCookieReplacesUnreadable =
        pendingLayoutReplacesUnreadable ??
        (nextAccountNavLayout && value.nav_layout !== null);
      // Mirror the layout for the server-rendered first paint. A readable
      // account layout replaces an unreadable (future-version) mirror, and
      // comparing the cookie value repairs one left by another tab or build.
      mirrorNavLayoutCookie(navLayout, ownedCookieReplacesUnreadable);
    }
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
        if (
          pendingCrossTabCookieState &&
          !accountSessionStale &&
          pendingCrossTabCookieState.ownerId === accountOwnerId
        ) {
          accountCookieOwned = pendingCrossTabCookieState.owned;
          ownedCookieNavLayout = pendingCrossTabCookieState.layout;
          ownedCookieReplacesUnreadable =
            pendingCrossTabCookieState.replacesUnreadable;
          if (accountCookieOwned && ownedCookieNavLayout) {
            mirrorNavLayoutCookie(
              ownedCookieNavLayout,
              ownedCookieReplacesUnreadable,
            );
          }
        }
        pendingCrossTabCookieState = undefined;
        baseSettings = getLocalSettings();
        resolvedSettings = undefined;
        deviceNavLayoutConfirmed = false;
        clearDeviceNavLayoutUnsaved();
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

/** A successful account read supersedes cache broadcasts seen before it. */
export function clearPendingCrossTabCookieState() {
  pendingCrossTabCookieState = undefined;
}

/** Track whether this tab's active account outbox still has a layout edit. */
export function notePendingNavLayout(pending: boolean) {
  localNavLayoutPending = pending;
}

function clearDeviceNavLayoutUnsaved() {
  deviceNavLayoutUnsaved = false;
  deviceNavLayoutUnsavedBase = undefined;
}

/** Record whether an in-memory device-only layout reached device storage. */
export function noteDeviceNavLayoutPersisted(persisted: boolean) {
  if (persisted) {
    clearDeviceNavLayoutUnsaved();
    return;
  }
  if (!deviceNavLayoutUnsaved) {
    deviceNavLayoutUnsavedBase = getLocalSettings().navLayout;
  }
  deviceNavLayoutUnsaved = true;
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
  unknownAuthSessionOwner =
    safeLocalStorage.getItem(ACCOUNT_SESSION_KEY) ?? undefined;
  unknownAuthSessionChanged = false;
  unknownAuthHold = true;
  const restoredEntry = unknownAuthNavLayoutEdit
    ? {
        layout: unknownAuthNavLayoutEdit,
        owner: unknownAuthNavLayoutEditOwner,
      }
    : readPersistedUnknownAuthNavLayoutEntry();
  const restoredEdit =
    restoredEntry &&
    isUnknownAuthEditForSession(restoredEntry.owner, unknownAuthSessionOwner)
      ? restoredEntry.layout
      : undefined;
  accountOwnerId = undefined;
  accountSessionStale = false;
  suspendedAccountCookie = undefined;
  // No account preference session is active during the hold; a previous
  // session's pending flag must not block retained-mirror cache refreshes.
  localNavLayoutPending = false;
  heldServerNavLayout = layout;
  // Only an edit made during a hold is kept in memory; a persisted edit
  // restored after a reload stays in tab storage so StrictMode's initial
  // effect cleanup does not consume and commit it as a new edit.
  accountCookieOwned = layout !== undefined || restoredEdit !== undefined;
  ownedCookieNavLayout = restoredEdit ?? layout;
  ownedCookieReplacesUnreadable = ownedCookieNavLayout !== undefined;
  // With a restored edit or a server-painted readable layout, show that over
  // the device layout; otherwise keep showing this device's layout while auth
  // is unknown.
  const shown = restoredEdit ?? layout ?? getLocalSettings().navLayout;
  if (restoredEdit) mirrorNavLayoutCookie(restoredEdit, true);
  baseSettings = { ...baseSettings, navLayout: shown };
  if (resolvedSettings) {
    resolvedSettings = { ...resolvedSettings, navLayout: shown };
  }
}

export interface UnknownAuthNavLayoutHandoff {
  /** Pending edit that still belongs to `expectedOwner` and may be synced. */
  accountEdit?: NavLayout;
  /** Pending edit whose session changed and must stay local to this device. */
  localEdit?: NavLayout;
  /** True when the browser session changed away from the outage's session. */
  sessionChanged: boolean;
  /**
   * True when the edit was made during this module's hold. A restored edit is
   * a replay and must not replace a sibling tab's newer durable pending slot.
   */
  fresh: boolean;
}

/** True while the initial unknown-auth hold is active. */
export function isUnknownAuthNavLayoutHeld(): boolean {
  return unknownAuthHold;
}

/**
 * Resolve any layout edited during an unknown-auth outage against the account
 * that just authenticated. If another tab switched accounts or signed out
 * since the edit was made, keep the edit local instead of pushing it into the
 * new account's preferences.
 */
export function resolveUnknownAuthNavLayoutEdit(
  expectedOwner: string,
): UnknownAuthNavLayoutHandoff {
  const inMemoryLayout = unknownAuthNavLayoutEdit;
  const fresh = inMemoryLayout !== undefined;
  const entry =
    inMemoryLayout !== undefined
      ? {
          layout: inMemoryLayout,
          owner: unknownAuthNavLayoutEditOwner,
        }
      : readPersistedUnknownAuthNavLayoutEntry();
  const currentMarker =
    safeLocalStorage.getItem(ACCOUNT_SESSION_KEY) ?? undefined;
  const holdSessionChanged =
    unknownAuthSessionChanged ||
    (unknownAuthSessionOwner !== undefined &&
      unknownAuthSessionOwner !== expectedOwner) ||
    (unknownAuthHold &&
      unknownAuthSessionOwner !== undefined &&
      currentMarker !== unknownAuthSessionOwner) ||
    (unknownAuthHold &&
      unknownAuthSessionOwner === undefined &&
      currentMarker !== undefined &&
      currentMarker !== expectedOwner);
  const editOwner = entry?.owner;
  const editSessionChanged =
    entry !== undefined &&
    (holdSessionChanged ||
      (typeof editOwner === "string" && editOwner !== expectedOwner) ||
      (editOwner === null && currentMarker !== undefined) ||
      (editOwner === undefined &&
        !isLegacyUnknownAuthEditForAccount(
          entry.layout,
          expectedOwner,
          currentMarker,
        )));
  unknownAuthNavLayoutEdit = undefined;
  unknownAuthNavLayoutEditOwner = undefined;
  if (editSessionChanged) {
    return {
      localEdit: entry.layout,
      sessionChanged: true,
      fresh,
    };
  }
  if (entry) {
    savePersistedUnknownAuthNavLayout(undefined);
  }
  return {
    accountEdit: entry?.layout,
    sessionChanged: holdSessionChanged,
    fresh,
  };
}

/**
 * Hand off a layout edited during an unknown-auth hold, if any. A commit path
 * keeps the persisted copy until the device write succeeds. The owner is
 * returned explicitly so a logout reset does not depend on hidden module
 * state having been prepared by this call.
 */
export function takeUnknownAuthNavLayoutEntry(
  keepPersistent = false,
): UnknownAuthNavLayoutEntry | undefined {
  const entry = unknownAuthNavLayoutEdit
    ? {
        layout: unknownAuthNavLayoutEdit,
        owner: unknownAuthNavLayoutEditOwner,
      }
    : readPersistedUnknownAuthNavLayoutEntry();
  unknownAuthNavLayoutEdit = undefined;
  unknownAuthNavLayoutEditOwner = undefined;
  if (!keepPersistent) savePersistedUnknownAuthNavLayout(undefined);
  return entry;
}

/** Layout-only helper for callers that do not reset the cookie mirror. */
export function takeUnknownAuthNavLayoutEdit(
  keepPersistent = false,
): NavLayout | undefined {
  return takeUnknownAuthNavLayoutEntry(keepPersistent)?.layout;
}

function activeUnknownAuthNavLayoutEdit(): NavLayout | undefined {
  if (unknownAuthSessionChanged) return undefined;
  const entry = unknownAuthNavLayoutEdit
    ? {
        layout: unknownAuthNavLayoutEdit,
        owner: unknownAuthNavLayoutEditOwner,
      }
    : readPersistedUnknownAuthNavLayoutEntry();
  if (!entry) return undefined;
  return isUnknownAuthEditForSession(entry.owner, unknownAuthSessionOwner)
    ? entry.layout
    : undefined;
}

/**
 * Stop holding the server-painted layout once auth resolves. Passing the
 * captured edit commits it to the device key when the edit cannot reach an
 * account (logout or a signed-out reload during the outage).
 */
export function releaseUnknownAuthNavLayout(commitEdit?: NavLayout) {
  if (!unknownAuthHold && !commitEdit) return;
  const keepMirror = accountCookieOwned;
  unknownAuthHold = false;
  heldServerNavLayout = undefined;
  unknownAuthNavLayoutEdit = undefined;
  unknownAuthNavLayoutEditOwner = undefined;
  // A route unmount keeps a server-painted account mirror owned; logout and a
  // committed device edit transfer the cookie to the device layout.
  accountCookieOwned = commitEdit ? false : keepMirror;
  if (!accountCookieOwned) {
    ownedCookieNavLayout = undefined;
    ownedCookieReplacesUnreadable = false;
  }
  baseSettings = getLocalSettings();
  if (commitEdit) {
    baseSettings = { ...baseSettings, navLayout: commitEdit };
    const saved = saveLocalSettingsBlob(baseSettings);
    noteDeviceNavLayoutPersisted(saved);
    // Keep the durable pending edit when the device write fails (for example
    // a full localStorage) so a later reload can retry instead of losing it.
    if (saved) savePersistedUnknownAuthNavLayout(undefined);
  } else {
    savePersistedUnknownAuthNavLayout(undefined);
    clearDeviceNavLayoutUnsaved();
  }
  resolvedSettings = undefined;
  emitChange();
}

/**
 * Release the unknown-auth hold when the workspace unmounts or StrictMode
 * replays its initial effects. An edit made during this mount stays pending
 * in memory/tab storage so the next workspace mount can hand it to the
 * authenticated account; it is not committed to the shared device key here.
 */
export function releaseUnknownAuthNavLayoutAfterUnmount() {
  if (!unknownAuthHold) return;
  const retainedOwner =
    accountCookieOwned && !unknownAuthSessionChanged
      ? unknownAuthSessionOwner
      : undefined;
  unknownAuthHold = false;
  heldServerNavLayout = undefined;
  unknownAuthSessionOwner = undefined;
  unknownAuthSessionChanged = false;
  // The edit itself stays in tab storage (written when it was made) for the
  // next workspace mount; only the in-memory hold marker is dropped.
  unknownAuthNavLayoutEdit = undefined;
  unknownAuthNavLayoutEditOwner = undefined;
  if (!accountCookieOwned) {
    ownedCookieNavLayout = undefined;
    ownedCookieReplacesUnreadable = false;
  } else if (retainedOwner !== undefined) {
    accountOwnerId = retainedOwner;
  }
  baseSettings = getLocalSettings();
  clearDeviceNavLayoutUnsaved();
  resolvedSettings = undefined;
  emitChange();
}

/**
 * Reset the cookie mirror to this device's layout when the signed-in session
 * ends or switches accounts. A workspace unmount (route change) keeps the
 * account mirror for the next first paint, and an unreadable future-version
 * cookie is left for the newer client. When another tab owns the shared
 * session marker, a stale tab must not clear it or overwrite its cookie while
 * switching to the new owner; that owner's activation takes over instead.
 */
export function resetNavLayoutCookie(previousOwner?: string | null) {
  if (preferenceEdit) return;
  const markerOwner = safeLocalStorage.getItem(ACCOUNT_SESSION_KEY);
  const expectedOwner =
    accountOwnerId ?? previousOwner ?? unknownAuthSessionOwner;
  const sessionChanged = unknownAuthSessionChanged;
  unknownAuthSessionOwner = undefined;
  unknownAuthSessionChanged = false;
  if (
    markerOwner !== null &&
    (accountSessionStale || sessionChanged || markerOwner !== expectedOwner)
  ) {
    return;
  }
  accountCookieOwned = false;
  ownedCookieNavLayout = undefined;
  ownedCookieReplacesUnreadable = false;
  accountOwnerId = undefined;
  accountSessionStale = false;
  suspendedAccountCookie = undefined;
  markAccountSession(undefined);
  mirrorNavLayoutCookie(
    deviceNavLayoutUnsaved
      ? baseSettings.navLayout
      : getLocalSettings().navLayout,
  );
}

/**
 * A preferences request was rejected with 403/409: this tab no longer owns
 * the account session marker or cookie mirror, but must not overwrite a
 * session another tab may already have taken over.
 */
export function releaseAccountCookieOwnership() {
  if (!accountCookieOwned && !accountOwnerId) return;
  retireAccountCookieOwnership();
  emitChange();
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
      if (layoutEdited && !accountSessionStale) {
        mirrorNavLayoutCookie(baseSettings.navLayout, true);
      }
      return;
    }
    noteDeviceNavLayoutPersisted(saveLocalSettingsBlob(baseSettings));
    if (!accountCookieOwned && !accountSessionStale) {
      mirrorNavLayoutCookie(baseSettings.navLayout, layoutEdited);
    }
    return;
  }
  // Account preferences never leak back into the legacy shared-origin key.
  // Before the read settles, a layout edit may still land on the account, so
  // the shared key keeps the device layout until a read confirms otherwise.
  const legacy = getLocalSettings();
  const saved = saveLocalSettingsBlob({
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
  if (!accountNavLayout && deviceNavLayoutConfirmed) {
    noteDeviceNavLayoutPersisted(saved);
  }
  // The cookie keeps mirroring the account's layout, not the legacy blob.
  // An explicit layout edit may replace an unreadable (future-version) cookie.
  // While a sibling cache update is pending, same-tab device-local saves must
  // not write the old base layout back over that newer mirror.
  const pendingCrossTab = layoutEdited
    ? undefined
    : activePendingCrossTabCookieState();
  const mirroredPending =
    pendingCrossTab?.owned && pendingCrossTab.layout
      ? pendingCrossTab
      : undefined;
  const mirroredLayout = mirroredPending?.layout ?? baseSettings.navLayout;
  const mirroredReplacesUnreadable = mirroredPending
    ? mirroredPending.replacesUnreadable
    : layoutEdited;
  if (!accountSessionStale) {
    mirrorNavLayoutCookie(mirroredLayout, mirroredReplacesUnreadable);
  }
  if (accountCookieOwned) {
    ownedCookieNavLayout = mirroredLayout;
    if (layoutEdited) ownedCookieReplacesUnreadable = true;
    else if (mirroredPending) {
      ownedCookieReplacesUnreadable = mirroredPending.replacesUnreadable;
    }
  }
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

function reconcileSharedNavLayoutCookie() {
  if (accountSessionStale) return;
  if (unknownAuthHold) {
    // Another tab's device save can overwrite the shared cookie while we hold
    // an account layout or a pending edit during unknown auth.
    const edit = activeUnknownAuthNavLayoutEdit();
    if (edit) {
      mirrorNavLayoutCookie(edit, true);
    } else if (heldServerNavLayout) {
      mirrorNavLayoutCookie(heldServerNavLayout);
    } else {
      mirrorNavLayoutCookie(baseSettings.navLayout);
    }
    return;
  }
  if (preferenceEdit) {
    const pending = activePendingCrossTabCookieState();
    if (pending?.owned && pending.layout) {
      mirrorNavLayoutCookie(pending.layout, pending.replacesUnreadable);
    } else {
      mirrorNavLayoutCookie(baseSettings.navLayout);
    }
    return;
  }
  // After the workspace unmounts, keep the owned account mirror instead of
  // letting another tab's device-local save replace it.
  if (accountCookieOwned && ownedCookieNavLayout) {
    mirrorNavLayoutCookie(ownedCookieNavLayout, ownedCookieReplacesUnreadable);
    return;
  }
  mirrorNavLayoutCookie(baseSettings.navLayout);
}

function retireAccountCookieOwnership(suspend = false) {
  if (suspend && accountOwnerId) {
    suspendedAccountCookie = {
      ownerId: accountOwnerId,
      owned: accountCookieOwned,
      layout: ownedCookieNavLayout,
      replacesUnreadable: ownedCookieReplacesUnreadable,
    };
  } else {
    suspendedAccountCookie = undefined;
  }
  accountCookieOwned = false;
  ownedCookieNavLayout = undefined;
  ownedCookieReplacesUnreadable = false;
  accountOwnerId = undefined;
  accountSessionStale = true;
  pendingCrossTabCookieState = undefined;
}

function resumeAccountCookieOwnership(snapshot: SuspendedAccountCookie) {
  accountOwnerId = snapshot.ownerId;
  accountSessionStale = false;
  suspendedAccountCookie = undefined;
  if (preferenceEdit) {
    if (accountNavLayout) {
      accountCookieOwned = true;
      ownedCookieNavLayout = baseSettings.navLayout;
      ownedCookieReplacesUnreadable = snapshot.replacesUnreadable;
    } else {
      accountCookieOwned = false;
      ownedCookieNavLayout = undefined;
      ownedCookieReplacesUnreadable = false;
    }
    reconcileSharedNavLayoutCookie();
  } else {
    accountCookieOwned = snapshot.owned;
    ownedCookieNavLayout = snapshot.layout;
    ownedCookieReplacesUnreadable = snapshot.replacesUnreadable;
    if (accountCookieOwned && ownedCookieNavLayout !== undefined) {
      mirrorNavLayoutCookie(
        ownedCookieNavLayout,
        ownedCookieReplacesUnreadable,
      );
    } else {
      mirrorNavLayoutCookie(baseSettings.navLayout);
    }
  }
  emitChange();
}

function readSharedStorageSettings(storageCleared = false) {
  const unsavedLayout = deviceNavLayoutUnsaved
    ? baseSettings.navLayout
    : undefined;
  const knownStored = deviceNavLayoutUnsavedBase;
  const incomingLayout = getLocalSettings().navLayout;
  baseSettings = readSharedSettings();
  if (unsavedLayout) {
    if (
      storageCleared ||
      knownStored === undefined ||
      sameNavLayout(incomingLayout, knownStored)
    ) {
      // Another tab's unrelated device-settings write (or a storage clear)
      // must not discard a device layout this tab could not persist.
      baseSettings = { ...baseSettings, navLayout: unsavedLayout };
    } else {
      // A different layout came from another tab's explicit edit; adopt it
      // instead of keeping a stale unsaved value over the newer shared state.
      clearDeviceNavLayoutUnsaved();
    }
  }
}

function resolveAccountCacheCookieState(
  ownerId: string,
  key: string,
  newValue: string | null,
):
  | {
      owned: boolean;
      layout: NavLayout | undefined;
      replacesUnreadable: boolean;
    }
  | undefined {
  const versionedKey = `${PREFERENCES_KEY_PREFIX}v2.${ownerId}`;
  const legacyKey = `${PREFERENCES_KEY_PREFIX}${ownerId}`;
  if (key !== versionedKey && key !== legacyKey) return undefined;
  if (newValue === null) {
    if (key === legacyKey && safeLocalStorage.getItem(versionedKey) !== null) {
      return undefined;
    }
    return { owned: false, layout: undefined, replacesUnreadable: false };
  }
  let parsedRaw: unknown;
  try {
    parsedRaw = JSON.parse(newValue);
  } catch {
    return key === versionedKey
      ? { owned: false, layout: undefined, replacesUnreadable: false }
      : undefined;
  }
  if (!parsedRaw || typeof parsedRaw !== "object" || Array.isArray(parsedRaw)) {
    return key === versionedKey
      ? { owned: false, layout: undefined, replacesUnreadable: false }
      : undefined;
  }
  if (key === legacyKey && !Object.hasOwn(parsedRaw, "nav_layout")) {
    // Older builds omit `nav_layout` from the legacy cache; leave the retained
    // account mirror untouched rather than dropping it on an unrelated save.
    return undefined;
  }
  const parsed = parsePreferences(parsedRaw);
  if (!Object.hasOwn(parsed, "nav_layout")) {
    return { owned: false, layout: undefined, replacesUnreadable: false };
  }
  return {
    owned: true,
    layout: parsed.nav_layout ?? createDefaultNavLayout(),
    replacesUnreadable: parsed.nav_layout !== null,
  };
}

function inferPreferencesCacheOwner(key: string): string | undefined {
  if (!key.startsWith(PREFERENCES_KEY_PREFIX)) return undefined;
  const rest = key.slice(PREFERENCES_KEY_PREFIX.length);
  if (rest.startsWith("v2.")) {
    const ownerId = rest.slice(3);
    return ownerId || undefined;
  }
  if (
    rest.startsWith("unknown-auth.") ||
    rest.endsWith(".pending") ||
    rest.endsWith(".pending.nav-layout")
  ) {
    return undefined;
  }
  return rest || undefined;
}

function refreshRetainedAccountCookieFromCache(
  key: string,
  newValue: string | null,
) {
  if (preferenceEdit) {
    if (!localNavLayoutPending && accountOwnerId && !accountSessionStale) {
      const next = resolveAccountCacheCookieState(
        accountOwnerId,
        key,
        newValue,
      );
      if (next) {
        pendingCrossTabCookieState = {
          ownerId: accountOwnerId,
          ...next,
        };
      }
    }
  } else if (!localNavLayoutPending) {
    let ownerId = accountOwnerId;
    if (
      !ownerId &&
      accountCookieOwned &&
      !accountSessionStale &&
      !unknownAuthHold
    ) {
      // A server-painted mirror retained after unmounting from a hold without
      // a session marker still needs the same-account cache to refresh it.
      const inferred = inferPreferencesCacheOwner(key);
      const marker = safeLocalStorage.getItem(ACCOUNT_SESSION_KEY) ?? undefined;
      if (inferred && (marker === undefined || marker === inferred)) {
        ownerId = inferred;
        accountOwnerId = inferred;
      }
    }
    if (ownerId) {
      const next = resolveAccountCacheCookieState(ownerId, key, newValue);
      if (next) {
        accountCookieOwned = next.owned;
        ownedCookieNavLayout = next.layout;
        ownedCookieReplacesUnreadable = next.replacesUnreadable;
      }
    }
  }
  if (suspendedAccountCookie) {
    const next = resolveAccountCacheCookieState(
      suspendedAccountCookie.ownerId,
      key,
      newValue,
    );
    if (next) {
      suspendedAccountCookie = {
        ...suspendedAccountCookie,
        owned: next.owned,
        layout: next.layout,
        replacesUnreadable: next.replacesUnreadable,
      };
    }
  }
}

function handleStorage(event: StorageEvent) {
  if (event.storageArea && event.storageArea !== localStorage) {
    return;
  }

  ensureBaseSettingsLoaded();

  if (event.key === ACCOUNT_SESSION_KEY) {
    const nextOwner = event.newValue ?? undefined;
    if (unknownAuthHold) {
      if (nextOwner !== unknownAuthSessionOwner) {
        unknownAuthSessionChanged = true;
        retireAccountCookieOwnership(false);
        emitChange();
      } else if (unknownAuthSessionChanged && unknownAuthSessionOwner) {
        // Another tab signed out and back into the account this hold captured.
        // The edit belongs to that session again, so restore the hold mirror
        // instead of keeping it device-local forever.
        unknownAuthSessionChanged = false;
        accountSessionStale = false;
        const restoredEdit = activeUnknownAuthNavLayoutEdit();
        const restoredLayout = restoredEdit ?? heldServerNavLayout;
        accountCookieOwned = restoredLayout !== undefined;
        ownedCookieNavLayout = restoredLayout;
        ownedCookieReplacesUnreadable = restoredLayout !== undefined;
        if (restoredEdit) mirrorNavLayoutCookie(restoredEdit, true);
        else if (heldServerNavLayout) {
          mirrorNavLayoutCookie(heldServerNavLayout);
        }
        emitChange();
      }
      return;
    }
    if (nextOwner && nextOwner === accountOwnerId) return;
    if (accountSessionStale) {
      if (!nextOwner) return;
      if (suspendedAccountCookie?.ownerId === nextOwner) {
        resumeAccountCookieOwnership(suspendedAccountCookie);
      } else {
        suspendedAccountCookie = undefined;
      }
      return;
    }
    if (!accountCookieOwned && !accountOwnerId) return;
    retireAccountCookieOwnership(true);
    emitChange();
    return;
  }

  if (event.key?.startsWith(PREFERENCES_KEY_PREFIX)) {
    refreshRetainedAccountCookieFromCache(event.key, event.newValue);
    return;
  }

  if (event.key === null) {
    readSharedStorageSettings(true);
    if (unknownAuthHold) {
      baseSettings = {
        ...baseSettings,
        navLayout:
          activeUnknownAuthNavLayoutEdit() ??
          heldServerNavLayout ??
          baseSettings.navLayout,
      };
    }
    reconcileSharedNavLayoutCookie();
    threadModelNames.clear();
    threadEfforts.clear();
    emitChange();
    return;
  }

  if (event.key === LOCAL_SETTINGS_KEY) {
    readSharedStorageSettings();
    if (unknownAuthHold) {
      baseSettings = {
        ...baseSettings,
        navLayout:
          activeUnknownAuthNavLayoutEdit() ??
          heldServerNavLayout ??
          baseSettings.navLayout,
      };
    }
    reconcileSharedNavLayoutCookie();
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
  // Another tab starting a different session takes over the shared cookie
  // until this tab activates an account again (accountSessionStale).
  if (!accountSessionStale) {
    if (preferenceEdit) {
      if (!hasNavLayoutCookie()) mirrorNavLayoutCookie(baseSettings.navLayout);
    } else if (accountCookieOwned && ownedCookieNavLayout) {
      mirrorNavLayoutCookie(
        ownedCookieNavLayout,
        ownedCookieReplacesUnreadable,
      );
    } else if (!accountCookieOwned) {
      mirrorNavLayoutCookie(baseSettings.navLayout);
    }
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
  if (layoutEdited) {
    pendingCrossTabCookieState = undefined;
  }
  if (layoutEdited && unknownAuthHold) {
    // An explicit edit takes over the screen and cookie mirror while the hold
    // stays active, so the device key keeps this device's layout until auth
    // resolves the edit's ownership. Persist it immediately so a hard reload
    // during the outage still replays it instead of treating the cookie as an
    // unedited server seed.
    unknownAuthNavLayoutEdit = baseSettings.navLayout;
    unknownAuthNavLayoutEditOwner = unknownAuthSessionOwner ?? null;
    savePersistedUnknownAuthNavLayout(
      unknownAuthNavLayoutEdit,
      unknownAuthNavLayoutEditOwner,
    );
    if (!accountSessionStale) {
      accountCookieOwned = true;
      ownedCookieNavLayout = unknownAuthNavLayoutEdit;
      ownedCookieReplacesUnreadable = true;
    }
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
