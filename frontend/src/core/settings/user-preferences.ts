import { useEffect } from "react";

import { fetch as apiFetch } from "@/core/api/fetcher";
import { getBackendBaseURL } from "@/core/config";
import type { Locale } from "@/core/i18n/locale";

import {
  getLocalSettings,
  hasProtectedNavLayoutCookie,
  safeLocalStorage,
  saveLocalSettingsBlob,
  type LocalSettings,
} from "./local";
import { sameNavLayout, type NavLayout } from "./nav-layout";
import {
  parsePreferences,
  PreferencesSync,
  type Preferences,
} from "./preferences-sync";
import {
  activatePreferences,
  confirmDeviceNavLayout,
  getBaseSettingsSnapshot,
  noteDeviceNavLayoutPersisted,
  releaseAccountCookieOwnership,
} from "./store";

const PREFIX = "deerflow.preferences.";

// The UI language the user reads DeerFlow in, reported by the I18nProvider.
// The Gateway words scheduled-task IM notices in the account's `locale`
// preference, so a running preference session keeps that preference equal
// to this value (see `startUserPreferences`).
let uiLocale: Locale | null = null;
const uiLocaleListeners = new Set<() => void>();

/** Record the UI language; a signed-in session saves it as `locale` when the account's differs. */
export function reportUiLocale(locale: Locale) {
  if (uiLocale === locale) return;
  uiLocale = locale;
  for (const listener of uiLocaleListeners) listener();
}

/**
 * Keep the account's `locale` preference equal to the UI language: called by
 * the I18nProvider with its current locale (initial cookie/browser language
 * and every switch). Only a signed-in session with session auth writes it;
 * with auth disabled nothing is sent and the Gateway falls back to
 * `channel_connections.notification_locale`. Failures retry in the
 * background like the other preferences and never surface.
 */
export function useSyncLocalePreference(locale: Locale) {
  useEffect(() => {
    reportUiLocale(locale);
  }, [locale]);
}

function readJSON(read: () => string | null): Preferences {
  try {
    return parsePreferences(JSON.parse(read() ?? "{}"));
  } catch {
    return {};
  }
}

class PreferenceRequestError extends Error {
  constructor(
    readonly status: number,
    readonly detail: unknown,
  ) {
    super(`Preferences request failed: ${status}`);
  }
}

/** True when a 422 names the given field as an invalid or unknown body field. */
function rejectsField(error: unknown, field: keyof Preferences): boolean {
  if (!(error instanceof PreferenceRequestError) || error.status !== 422)
    return false;
  // FastAPI wraps validation errors as `{"detail": [{loc: [...]}]}`.
  const entries = (error.detail as { detail?: unknown } | null)?.detail;
  return (
    Array.isArray(entries) &&
    entries.some((entry) => {
      const loc = (entry as { loc?: unknown } | null)?.loc;
      return (
        Array.isArray(loc) &&
        loc.length >= 2 &&
        loc[0] === "body" &&
        loc[1] === field
      );
    })
  );
}

export function preferencesFromSettings(settings: LocalSettings): Preferences {
  return {
    notification_enabled: settings.notification.enabled,
    model_name: settings.context.model_name ?? null,
    mode: settings.context.mode ?? null,
    reasoning_effort: settings.context.reasoning_effort ?? null,
    nav_layout: settings.navLayout,
  };
}

/** Network lifecycle is attached to the authenticated workspace, never render. */
export function startUserPreferences(
  userId: string,
  initialNavLayout?: NavLayout,
  initialPendingNavLayout?: NavLayout,
) {
  const legacyKey = `${PREFIX}${userId}`;
  // Version the confirmed cache: an older tab parses away `nav_layout`, so
  // sharing one serialized representation would make each tab overwrite the
  // other's cache and wake it again. Keep reading the legacy cache as a
  // pre-read fallback and wake when an older tab updates it, but only write
  // the versioned key from this client.
  const key = `${PREFIX}v2.${userId}`;
  // sessionStorage is tab-local; a sibling tab cannot overwrite our outbox.
  const outbox = `${legacyKey}.pending`;
  // Layout edits must also survive closing this tab, so the pending layout has
  // its own per-account durable slot instead of living only in the session
  // outbox or being copied into the shared device key.
  const pendingNavKey = `${legacyKey}.pending.nav-layout`;
  const readDurablePendingNavLayout = (): Preferences => {
    try {
      const raw = safeLocalStorage.getItem(pendingNavKey);
      return raw ? readJSON(() => raw) : {};
    } catch {
      return {};
    }
  };
  const writeDurablePendingNavLayout = (
    layout: Preferences["nav_layout"] | undefined,
  ) => {
    if (layout === undefined) {
      safeLocalStorage.removeItem(pendingNavKey);
    } else {
      safeLocalStorage.setItem(
        pendingNavKey,
        JSON.stringify({ nav_layout: layout }),
      );
    }
  };
  const abort = new AbortController();
  let stopped = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let retryMs = 1000;
  let flushing = false;
  const request = async (method: "GET" | "PATCH", value?: Preferences) => {
    const response = await apiFetch(
      `${getBackendBaseURL()}/api/v1/auth/preferences`,
      {
        method,
        headers: {
          "Content-Type": "application/json",
          "X-Expected-User-Id": userId,
        },
        body: value ? JSON.stringify(value) : undefined,
        signal: AbortSignal.any([abort.signal, AbortSignal.timeout(15000)]),
        cache: "no-store",
      },
    );
    if (response.status === 409 || response.status === 403) {
      // A cookie can switch accounts in another tab before useAuth updates.
      // Keep this account's outbox, but never retry it under the new identity;
      // also release this tab's cookie mirror ownership so a rejected session
      // cannot restore the old account's layout after other tabs move on.
      stop(true);
    }
    if (!response.ok) {
      let detail: unknown;
      try {
        detail = await response.json();
      } catch {}
      throw new PreferenceRequestError(response.status, detail);
    }
    return response;
  };
  let apply: (value: Preferences) => void = () => undefined;
  // What the account currently holds (confirmed plus pending edits), whether
  // the server's copy has been read at least once, and whether that Gateway
  // knows the `locale` preference (an older one rejects unknown fields, which
  // would hold every other preference edit in the outbox).
  let effective: Preferences = {};
  let remoteLoaded = false;
  let localeSupported = false;
  // Whether this Gateway knows the `nav_layout` preference. An older one
  // rejects unknown fields with 422, which the outbox would retry forever,
  // holding every other preference edit; an unknown or unparsable layout is
  // kept read-only for the same reason.
  let navSupported = false;
  let navWritable = false;
  // A Gateway that answered GET with the field but rejected it on PATCH (a
  // rolling deploy across mixed versions): stop sending it and keep the layout
  // device-local for the rest of this session.
  let navRejected = false;
  // The UI language this session last reconciled with the account.
  let syncedLocale: Locale | null = null;
  const syncLocale = () => {
    if (stopped || !remoteLoaded || !localeSupported || uiLocale === null)
      return;
    // Once per session (after the first read) and on every language switch.
    // A later read showing another device's language is not written back, so
    // two devices in different languages do not overwrite each other on
    // every focus.
    if (syncedLocale === uiLocale) return;
    syncedLocale = uiLocale;
    if (effective.locale === uiLocale) return;
    sync.edit({ locale: uiLocale });
    wake();
  };
  const cached = readJSON(
    () => safeLocalStorage.getItem(key) ?? safeLocalStorage.getItem(legacyKey),
  );
  let pending = readJSON(() => window.sessionStorage.getItem(outbox));
  const durablePending = readDurablePendingNavLayout();
  if (
    Object.hasOwn(durablePending, "nav_layout") &&
    !Object.hasOwn(pending, "nav_layout")
  ) {
    // A layout saved before the tab closed rejoins the outbox and is replayed
    // after the read; it is an explicit edit, not an unedited server seed.
    pending = { ...pending, nav_layout: durablePending.nav_layout };
  }
  if (initialPendingNavLayout) {
    // A layout edited during an initial unknown-auth outage joins this
    // account's outbox; the first read decides whether the Gateway can store
    // it before any PATCH runs, and a reload keeps it.
    pending = { ...pending, nav_layout: initialPendingNavLayout };
  }
  if (Object.hasOwn(pending, "nav_layout")) {
    try {
      window.sessionStorage.setItem(outbox, JSON.stringify(pending));
    } catch {}
  }
  let savedPendingNavLayout: Preferences["nav_layout"] | undefined =
    Object.hasOwn(pending, "nav_layout") ? pending.nav_layout : undefined;
  if (savedPendingNavLayout !== undefined) {
    writeDurablePendingNavLayout(savedPendingNavLayout);
  }
  // The server-rendered cookie holds the signed-in account's layout. It wins
  // over the cached layout for the pre-read paint and must not be replaced by
  // a stale cache (or by the device layout when the cookie is unreadable)
  // before the first read resolves. A readable cookie written by this client
  // is not evidence of the server paint, so it does not suppress the cache.
  // A pending layout edit still wins last.
  let starting: Preferences;
  if (initialNavLayout && !Object.hasOwn(pending, "nav_layout")) {
    starting = { ...cached, nav_layout: initialNavLayout };
  } else if (!initialNavLayout && hasProtectedNavLayoutCookie()) {
    starting = { ...cached };
    delete starting.nav_layout;
  } else {
    starting = cached;
  }
  // Keep the layout shown in this tab in device storage when the account
  // cannot store it. That covers an edit that is still waiting in the outbox
  // (made this session before the first read, or persisted by an earlier
  // session). A layout already acknowledged by the account is not pending and
  // must never leak into the shared device key.
  const preserveDeviceNavLayout = (hadPendingLayout: boolean) => {
    if (!hadPendingLayout) return;
    // Prefer the outbox copy: it is the latest edit even if a device-local
    // save from another tab raced with the read.
    const layout =
      sync.getPending().nav_layout ?? getBaseSettingsSnapshot().navLayout;
    const current = getLocalSettings();
    if (sameNavLayout(current.navLayout, layout)) {
      noteDeviceNavLayoutPersisted(true);
      return;
    }
    noteDeviceNavLayoutPersisted(
      saveLocalSettingsBlob({ ...current, navLayout: layout }),
    );
  };
  const sync = new PreferencesSync(
    {
      read: async () => {
        const body: unknown = await (await request("GET")).json();
        const record =
          typeof body === "object" && body !== null
            ? (body as Record<string, unknown>)
            : {};
        localeSupported = Object.hasOwn(record, "locale");
        // Once a PATCH has been refused, a later read on another replica must
        // not re-enable sending the field in this session.
        navSupported = !navRejected && Object.hasOwn(record, "nav_layout");
        const parsed = parsePreferences(body);
        // A stored layout this client cannot parse (a future version or a
        // malformed value) must never be overwritten by a write-back.
        navWritable =
          navSupported &&
          (record.nav_layout === null || Object.hasOwn(parsed, "nav_layout"));
        remoteLoaded = true;
        return parsed;
      },
      afterRead: () => {
        const hasPendingLayout = Object.hasOwn(sync.getPending(), "nav_layout");
        if (!navSupported) {
          confirmDeviceNavLayout();
          preserveDeviceNavLayout(hasPendingLayout);
          sync.discardPending("nav_layout");
          return;
        }
        if (!navWritable && hasPendingLayout) {
          // A pending layout came from an explicit user edit, which replaces a
          // read-only (unreadable or future-version) account layout instead of
          // being discarded as a routine write-back would be. The pending
          // PATCH below makes the account layout writable again.
          navWritable = true;
        }
      },
      rejectedField: (error, sent) => {
        if (
          !Object.hasOwn(sent, "nav_layout") ||
          !rejectsField(error, "nav_layout")
        ) {
          return undefined;
        }
        // The Gateway refuses the field; keep an edit from this session (or a
        // pending edit from an earlier session) on this device and never send
        // the field again this session.
        confirmDeviceNavLayout();
        preserveDeviceNavLayout(Object.hasOwn(sent, "nav_layout"));
        navSupported = false;
        navWritable = false;
        navRejected = true;
        return "nav_layout";
      },
      patch: async (value) => {
        await request("PATCH", value);
      },
      saveConfirmed: (value) => {
        const serialized = JSON.stringify(value);
        if (safeLocalStorage.getItem(key) !== serialized)
          safeLocalStorage.setItem(key, serialized);
      },
      apply: (value) => {
        effective = value;
        if (navRejected && Object.hasOwn(value, "nav_layout")) {
          // A rejected field must not keep owning the layout: show the device
          // layout the same way an older Gateway without the key does.
          const shown: Preferences = { ...value };
          delete shown.nav_layout;
          apply(shown);
        } else {
          apply(value);
        }
        // After the first read: save the UI language if the account differs.
        syncLocale();
      },
      savePending: (value) => {
        try {
          window.sessionStorage.setItem(outbox, JSON.stringify(value));
        } catch {}
        if (Object.hasOwn(value, "nav_layout")) {
          savedPendingNavLayout = value.nav_layout;
          writeDurablePendingNavLayout(value.nav_layout);
          return;
        }
        if (savedPendingNavLayout !== undefined) {
          // Clear the durable slot only when it still holds the layout this
          // sync session acknowledged or discarded, not a newer one another
          // tab or client may have written while this request was in flight.
          // Inspect the raw payload: parsePreferences drops a future or
          // malformed layout, which must not look like an empty slot to delete.
          const raw = safeLocalStorage.getItem(pendingNavKey);
          if (raw !== null) {
            try {
              const stored = JSON.parse(raw) as unknown;
              if (
                stored &&
                typeof stored === "object" &&
                !Array.isArray(stored) &&
                Object.hasOwn(stored, "nav_layout")
              ) {
                const storedLayout = (stored as Record<string, unknown>)
                  .nav_layout;
                const parsedStored = parsePreferences({
                  nav_layout: storedLayout,
                }).nav_layout;
                const same =
                  storedLayout === savedPendingNavLayout ||
                  (parsedStored != null &&
                    savedPendingNavLayout != null &&
                    sameNavLayout(parsedStored, savedPendingNavLayout));
                if (same) writeDurablePendingNavLayout(undefined);
              }
            } catch {}
          }
          savedPendingNavLayout = undefined;
        }
      },
    },
    starting,
    pending,
  );

  const wake = () => {
    if (stopped || flushing) return;
    clearTimeout(timer);
    flushing = true;
    void sync
      .flush()
      .then(() => {
        retryMs = 1000;
        flushing = false;
        // An edit can land after the loop saw an empty outbox but before this
        // continuation ran; do not leave it waiting for the next focus event.
        if (!stopped && sync.hasPending()) wake();
      })
      .catch(() => {
        flushing = false;
        if (stopped) return;
        timer = setTimeout(wake, retryMs);
        retryMs = Math.min(retryMs * 2, 30000);
      });
  };
  const detach = activatePreferences(
    { ...starting, ...pending },
    (before, after) => {
      const oldValue = preferencesFromSettings(before);
      const newValue = preferencesFromSettings(after);
      const changes = Object.fromEntries(
        Object.entries(newValue).filter(([field, value]) => {
          const previous = oldValue[field as keyof Preferences];
          if (field === "nav_layout") {
            const changed = !sameNavLayout(
              previous as NavLayout,
              value as NavLayout,
            );
            // A layout edit joins the outbox like every other preference, so it
            // survives another edit or a reload while the first read is in
            // flight. That read decides whether this Gateway accepts the field:
            // an older one discards the pending value before any PATCH runs,
            // and edits made after it stay device-local. An explicit edit at an
            // unreadable account layout is allowed to replace it.
            if (!changed) return false;
            if (remoteLoaded && !navSupported) return false;
            if (remoteLoaded && !navWritable) navWritable = true;
            return true;
          }
          return previous !== value;
        }),
      );
      if (Object.keys(changes).length) {
        sync.edit(parsePreferences(changes));
        wake();
      }
    },
    userId,
  );
  apply = detach.apply;
  const onStorage = (event: StorageEvent) => {
    if (event.key === key || event.key === legacyKey || event.key === null)
      wake();
  };
  function stop(relinquishOwnership = false) {
    if (stopped) {
      if (relinquishOwnership) releaseAccountCookieOwnership();
      return;
    }
    stopped = true;
    clearTimeout(timer);
    abort.abort();
    sync.stop();
    detach.stop();
    if (relinquishOwnership) releaseAccountCookieOwnership();
    window.removeEventListener("focus", wake);
    window.removeEventListener("online", wake);
    window.removeEventListener("storage", onStorage);
    uiLocaleListeners.delete(syncLocale);
  }
  window.addEventListener("focus", wake);
  window.addEventListener("online", wake);
  window.addEventListener("storage", onStorage);
  uiLocaleListeners.add(syncLocale);
  wake();
  return stop;
}
