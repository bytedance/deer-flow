"use client";

import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { useAuth } from "@/core/auth/AuthProvider";
import { isStaticWebsiteOnly } from "@/core/static-mode";

import type { NavLayout } from "./nav-layout";
import {
  holdUnknownAuthNavLayout,
  isUnknownAuthNavLayoutHeld,
  releaseUnknownAuthNavLayout,
  releaseUnknownAuthNavLayoutAfterUnmount,
  resetNavLayoutCookie,
  resolveUnknownAuthNavLayoutEdit,
  takeUnknownAuthNavLayoutEntry,
} from "./store";
import { startUserPreferences } from "./user-preferences";

const useClientLayoutEffect =
  typeof window === "undefined" ? useEffect : useLayoutEffect;

export function UserPreferencesBoundary({
  children,
  initialNavLayout,
}: {
  children: ReactNode;
  /** The layout the server rendered from the cookie, for the first account. */
  initialNavLayout?: NavLayout;
}) {
  const { user, authKnown } = useAuth();
  const owner =
    !isStaticWebsiteOnly() && user?.id !== "default" ? user?.id : undefined;
  // SSR and initial hydration render the same workspace with the settings
  // store's safe server snapshot. Initialize the browser cache before paint.
  const [activeOwner, setActiveOwner] = useState(owner);
  const initialNav = useRef(initialNavLayout);
  // The first owner to activate inherits the server-rendered layout. A later
  // owner, logout and re-login, or returning to the original owner must read
  // its own account instead of reusing this frozen prop.
  const firstOwner = useRef<string | null>(null);
  const leftOwner = useRef(false);
  const sawOtherOwner = useRef(false);
  const previousOwner = useRef<string | undefined>(undefined);
  // A failed auth refresh is unknown auth, not a confirmed logout: the user
  // is null there, so keep the previous owner (and its mounted workspace,
  // cookie mirror and layout seed) until auth resolves to a real owner.
  const authUnknown = authKnown === false;
  const resolvedOwner = authUnknown ? previousOwner.current : owner;
  const wasAuthUnknown = useRef(authUnknown);
  const pendingUnknownEdit = useRef<
    { layout: NavLayout; fresh: boolean } | undefined
  >(undefined);
  const initialAuthUnknown = useRef(authUnknown).current;
  const [, setHoldReady] = useState(0);
  // Before the sidebar subscribes, hold the server-painted account layout
  // during an initial unknown-auth outage so hydration and device-local saves
  // cannot replace the readable cookie mirror. A layout edit keeps a separate
  // marker so it can be pushed once after auth recovers, without touching the
  // shared device key if it reaches the account. This runs in a layout effect
  // (not render), so SSR requests never share held module state, and unmount
  // releases the hold. The re-render flushes the held layout before paint on a
  // client-side mount that did not use the server snapshot.
  useClientLayoutEffect(() => {
    if (!initialAuthUnknown) return;
    holdUnknownAuthNavLayout(initialNav.current);
    setHoldReady((value) => value + 1);
    return () => {
      releaseUnknownAuthNavLayoutAfterUnmount();
    };
  }, [initialAuthUnknown]);
  useClientLayoutEffect(() => {
    const unknown = authUnknown;
    const wasUnknown = wasAuthUnknown.current;
    wasAuthUnknown.current = unknown;
    if (wasUnknown && !unknown && isUnknownAuthNavLayoutHeld()) {
      if (resolvedOwner === undefined) {
        const entry = takeUnknownAuthNavLayoutEntry(true);
        // Unknown auth with no known owner resolving to a confirmed logout:
        // keep an edit that cannot reach the account on this device and drop
        // any account layout the server painted from a stale cookie.
        leftOwner.current = true;
        releaseUnknownAuthNavLayout(entry?.layout);
        resetNavLayoutCookie(entry?.owner ?? undefined);
      } else {
        const handoff = resolveUnknownAuthNavLayoutEdit(resolvedOwner);
        if (handoff.sessionChanged) {
          leftOwner.current = true;
          pendingUnknownEdit.current = undefined;
          releaseUnknownAuthNavLayout(handoff.localEdit);
        } else {
          pendingUnknownEdit.current =
            handoff.accountEdit !== undefined
              ? { layout: handoff.accountEdit, fresh: handoff.fresh }
              : undefined;
          releaseUnknownAuthNavLayout();
        }
      }
    }
  }, [authUnknown, resolvedOwner]);
  useClientLayoutEffect(() => {
    const before = previousOwner.current;
    previousOwner.current = resolvedOwner;
    if (before !== undefined && before !== resolvedOwner) {
      // Logout or account switch while mounted: the previous account's layout
      // must not stay in the cookie the server renders from. A route change
      // unmounts the boundary instead and keeps the mirror for the next paint.
      // A stale tab switching to the account another tab already owns leaves
      // the shared marker and cookie to that owner's activation.
      resetNavLayoutCookie();
    }
    if (!resolvedOwner) {
      if (firstOwner.current !== null) leftOwner.current = true;
    } else if (firstOwner.current === null) {
      firstOwner.current = resolvedOwner;
    } else if (firstOwner.current !== resolvedOwner) {
      sawOtherOwner.current = true;
    }
    let pendingEdit = pendingUnknownEdit.current;
    pendingUnknownEdit.current = undefined;
    if (resolvedOwner && !pendingEdit) {
      const handoff = resolveUnknownAuthNavLayoutEdit(resolvedOwner);
      if (handoff.sessionChanged) {
        leftOwner.current = true;
        if (handoff.localEdit) {
          releaseUnknownAuthNavLayout(handoff.localEdit);
        }
      } else if (handoff.accountEdit !== undefined) {
        pendingEdit = { layout: handoff.accountEdit, fresh: handoff.fresh };
      }
    }
    const seed =
      resolvedOwner &&
      resolvedOwner === firstOwner.current &&
      !leftOwner.current &&
      !sawOtherOwner.current
        ? initialNav.current
        : undefined;
    const stop = resolvedOwner
      ? startUserPreferences(
          resolvedOwner,
          seed,
          pendingEdit?.layout,
          pendingEdit?.fresh ?? false,
        )
      : undefined;
    if (!resolvedOwner && !authUnknown) {
      // A pending edit from an outage in this tab that reloaded into a
      // confirmed logout cannot reach an account, so keep it on the device.
      const entry = takeUnknownAuthNavLayoutEntry(true);
      if (entry) {
        releaseUnknownAuthNavLayout(entry.layout);
        resetNavLayoutCookie(entry.owner ?? undefined);
      }
    }
    setActiveOwner(resolvedOwner);
    return stop;
  }, [resolvedOwner]);
  // Only gate a subsequent account switch, keeping the old owner's settings
  // out of the new owner's consumers until the new cache is activated.
  if (resolvedOwner !== activeOwner) return null;
  return children;
}
