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
  const key = `${PREFIX}${userId}`;
  // sessionStorage is tab-local; a sibling tab cannot overwrite our outbox.
  const outbox = `${key}.pending`;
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
      // Keep this account's outbox, but never retry it under the new identity.
      stop();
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
  const cached = readJSON(() => safeLocalStorage.getItem(key));
  let pending = readJSON(() => window.sessionStorage.getItem(outbox));
  if (initialPendingNavLayout) {
    // A layout edited during an initial unknown-auth outage joins this
    // account's outbox; the first read decides whether the Gateway can store
    // it before any PATCH runs, and a reload keeps it.
    pending = { ...pending, nav_layout: initialPendingNavLayout };
    try {
      window.sessionStorage.setItem(outbox, JSON.stringify(pending));
    } catch {}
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
    if (sameNavLayout(current.navLayout, layout)) return;
    saveLocalSettingsBlob({ ...current, navLayout: layout });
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
        if (!navSupported || !navWritable) {
          confirmDeviceNavLayout();
          preserveDeviceNavLayout(
            Object.hasOwn(sync.getPending(), "nav_layout"),
          );
          sync.discardPending("nav_layout");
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
            // an older or read-only one discards the pending value before any
            // PATCH runs, and edits made after it stay device-local.
            if (remoteLoaded && (!navSupported || !navWritable)) return false;
            return changed;
          }
          return previous !== value;
        }),
      );
      if (Object.keys(changes).length) {
        sync.edit(parsePreferences(changes));
        wake();
      }
    },
  );
  apply = detach.apply;
  const onStorage = (event: StorageEvent) => {
    if (event.key === key || event.key === null) wake();
  };
  function stop() {
    if (stopped) return;
    stopped = true;
    clearTimeout(timer);
    abort.abort();
    sync.stop();
    detach.stop();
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
