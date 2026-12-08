"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useSyncExternalStore,
  type ReactNode,
} from "react";

import { useAuth } from "@/core/auth/AuthProvider";
import { hasPermission } from "@/core/auth/permissions";
import { useScheduledTasks } from "@/core/scheduled-tasks/hooks";
import {
  indexSidebarSchedules,
  isSidebarResult,
  resolveSidebarStatus,
} from "@/core/scheduled-tasks/sidebar-status";
import { safeLocalStorage } from "@/core/settings/local";
import { isStaticWebsiteOnly } from "@/core/static-mode";
import type { AgentThread } from "@/core/threads/types";

const empty = { enabled: false, ...indexSidebarSchedules([]) };
const ScheduleContext = createContext(empty);
const VIEWED_RESULT = "deerflow:sidebar-result-viewed";
const viewedWithoutStorage = new Map<string, string>();

function subscribeToViewedResults(onChange: () => void) {
  window.addEventListener(VIEWED_RESULT, onChange);
  window.addEventListener("storage", onChange);
  return () => {
    window.removeEventListener(VIEWED_RESULT, onChange);
    window.removeEventListener("storage", onChange);
  };
}

const noSubscription = () => () => undefined;

const readViewedResult = (key: string) =>
  viewedWithoutStorage.get(key) ?? safeLocalStorage.getItem(key);

export function SidebarScheduleProvider({
  children,
  enabled: featureEnabled,
}: {
  children: ReactNode;
  enabled: boolean;
}) {
  const { user } = useAuth();
  const enabled =
    featureEnabled &&
    !!user &&
    hasPermission(user, "threads:read") &&
    !isStaticWebsiteOnly();
  // A single shared list query for the expanded sidebar, never one per chat.
  const { data } = useScheduledTasks({ enabled, pollWhenEmpty: false });
  const index = useMemo(
    () => (enabled ? { enabled, ...indexSidebarSchedules(data ?? []) } : empty),
    [enabled, data],
  );
  return (
    <ScheduleContext.Provider value={index}>
      {children}
    </ScheduleContext.Provider>
  );
}

export function useSidebarThreadStatus(
  thread: AgentThread,
  userId: string | undefined,
  isActive: boolean,
) {
  const { enabled, byThread } = useContext(ScheduleContext);
  const { state, revision } = resolveSidebarStatus(
    enabled ? thread.execution_status : undefined,
    byThread.get(thread.thread_id),
    thread.execution_created_at,
  );
  const result = isSidebarResult(state)
    ? `${state}:${revision ?? thread.updated_at}`
    : null;
  const key =
    userId && result
      ? `deerflow.sidebar-result-viewed.${JSON.stringify([userId, thread.thread_id])}`
      : null;
  const viewed = useSyncExternalStore(
    key ? subscribeToViewedResults : noSubscription,
    () => key !== null && readViewedResult(key) === result,
    () => false,
  );

  const markViewed = useCallback(() => {
    if (!key || !result || readViewedResult(key) === result) return;
    if (safeLocalStorage.setItem(key, result)) {
      viewedWithoutStorage.delete(key);
    } else {
      viewedWithoutStorage.set(key, result);
    }
    window.dispatchEvent(new Event(VIEWED_RESULT));
  }, [key, result]);

  // Hide the active row's result immediately and remember it when navigating away.
  const autoViewed = isActive && result !== null;
  useEffect(() => {
    if (autoViewed) markViewed();
  }, [autoViewed, markViewed]);

  return { state, viewed: viewed || autoViewed, markViewed };
}

export function useSidebarSchedules() {
  return useContext(ScheduleContext);
}
