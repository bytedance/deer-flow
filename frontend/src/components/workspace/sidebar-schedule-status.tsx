"use client";

import {
  createContext,
  useContext,
  useMemo,
  useSyncExternalStore,
  type ReactNode,
} from "react";

import { useAuth } from "@/core/auth/AuthProvider";
import { hasPermission } from "@/core/auth/permissions";
import { useScheduledTasks } from "@/core/scheduled-tasks/hooks";
import {
  indexSidebarSchedules,
  resolveSidebarStatus,
} from "@/core/scheduled-tasks/sidebar-status";
import { safeLocalStorage } from "@/core/settings/local";
import { isStaticWebsiteOnly } from "@/core/static-mode";
import type { AgentThread } from "@/core/threads/types";

const empty = indexSidebarSchedules([]);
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

export function SidebarScheduleProvider({ children }: { children: ReactNode }) {
  const { user } = useAuth();
  const enabled =
    !!user && hasPermission(user, "threads:read") && !isStaticWebsiteOnly();
  // A single shared list query for the expanded sidebar, never one per chat.
  const { data } = useScheduledTasks({ enabled });
  const index = useMemo(
    () => (enabled && data ? indexSidebarSchedules(data) : empty),
    [enabled, data],
  );
  return (
    <ScheduleContext.Provider value={index}>
      {children}
    </ScheduleContext.Provider>
  );
}

export function useSidebarThreadStatus(thread: AgentThread, userId?: string) {
  const { byThread } = useContext(ScheduleContext);
  const { state, revision } = resolveSidebarStatus(
    thread.execution_status,
    byThread.get(thread.thread_id),
    thread.execution_created_at,
  );
  const result =
    state === "completed" || state === "failed"
      ? `${state}:${revision ?? thread.updated_at}`
      : null;
  const key =
    userId && result
      ? `deerflow.sidebar-result-viewed.${JSON.stringify([userId, thread.thread_id])}`
      : null;
  const viewed = useSyncExternalStore(
    key ? subscribeToViewedResults : noSubscription,
    () =>
      key !== null &&
      (viewedWithoutStorage.get(key) ?? safeLocalStorage.getItem(key)) ===
        result,
    () => false,
  );

  function markViewed() {
    if (!key || !result || viewed) return;
    if (safeLocalStorage.setItem(key, result)) {
      viewedWithoutStorage.delete(key);
    } else {
      viewedWithoutStorage.set(key, result);
    }
    window.dispatchEvent(new Event(VIEWED_RESULT));
  }

  return { state, viewed, markViewed };
}

export function useUnattachedSidebarTasks() {
  return useContext(ScheduleContext).unattached;
}
