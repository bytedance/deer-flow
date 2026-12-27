"use client";

import { createContext, useContext, useSyncExternalStore } from "react";

import { AUTH_DISABLED_USER } from "@/core/auth/auth-disabled-user";
import { useAuth } from "@/core/auth/AuthProvider";
import { isStaticWebsiteOnly } from "@/core/static-mode";
import { env } from "@/env";

const SingleUserContext = createContext(false);
export const BotDeskProvider = SingleUserContext.Provider;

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

export function useBotDeskUrl(): string | null {
  const singleUser = useContext(SingleUserContext);
  const { user } = useAuth();
  const url = useSyncExternalStore(subscribe, localDeskUrl, serverSnapshot);
  return singleUser &&
    user?.id === AUTH_DISABLED_USER.id &&
    !isStaticWebsiteOnly()
    ? url
    : null;
}
