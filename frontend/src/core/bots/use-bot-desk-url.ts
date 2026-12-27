"use client";

import { createContext, useContext, useSyncExternalStore } from "react";

import { AUTH_DISABLED_USER } from "@/core/auth/auth-disabled-user";
import { useAuth } from "@/core/auth/AuthProvider";
import { isStaticWebsiteOnly } from "@/core/static-mode";
import { env } from "@/env";

import { OWNER_DESK_PATH } from "./api";

export type BotDeskMode = "local" | "owner" | null;

const BotDeskContext = createContext<BotDeskMode>(null);
export const BotDeskProvider = BotDeskContext.Provider;

const subscribe = () => () => undefined;
const serverSnapshot = () => null;

function localDeskUrl() {
  const port = env.NEXT_PUBLIC_BOT_DESK_PORT;
  if (
    !port ||
    !/^[1-9]\d{0,4}$/.test(port) ||
    Number(port) > 65535 ||
    !["localhost", "127.0.0.1"].includes(window.location.hostname)
  ) {
    return null;
  }
  return `http://127.0.0.1:${port}`;
}

const workspaceOrigin = () => window.location.origin;

export function useBotDeskUrl(): string | null {
  const mode = useContext(BotDeskContext);
  const { user } = useAuth();
  const local = useSyncExternalStore(subscribe, localDeskUrl, serverSnapshot);
  const origin = useSyncExternalStore(
    subscribe,
    workspaceOrigin,
    serverSnapshot,
  );
  if (!mode || !user || isStaticWebsiteOnly()) return null;
  if (mode === "local") return user.id === AUTH_DISABLED_USER.id ? local : null;
  return origin && user.id !== AUTH_DISABLED_USER.id
    ? `${origin}${OWNER_DESK_PATH}${encodeURIComponent(user.id)}`
    : null;
}
