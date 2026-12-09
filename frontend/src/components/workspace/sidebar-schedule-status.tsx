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

const empty = {
  enabled: false,
  firstUseAt: Infinity,
  observedInFlight: new Map<string, string>(),
  ...indexSidebarSchedules([]),
};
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

const readSidebarValue = (key: string) =>
  viewedWithoutStorage.get(key) ?? safeLocalStorage.getItem(key);

function writeSidebarValue(key: string, value: string) {
  if (safeLocalStorage.setItem(key, value)) {
    viewedWithoutStorage.delete(key);
  } else {
    viewedWithoutStorage.set(key, value);
  }
  window.dispatchEvent(new Event(VIEWED_RESULT));
}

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
  const firstUseKey =
    enabled && user
      ? `deerflow.sidebar-result-since.${JSON.stringify(user.id)}`
      : null;
  const firstUseAt = useSyncExternalStore(
    firstUseKey ? subscribeToViewedResults : noSubscription,
    () => Number((firstUseKey && readSidebarValue(firstUseKey)) ?? Infinity),
    () => Infinity,
  );
  useEffect(() => {
    if (firstUseKey && !Number.isFinite(firstUseAt)) {
      writeSidebarValue(firstUseKey, String(Date.now()));
    }
  }, [firstUseKey, firstUseAt]);

  // Shared across virtualized rows, so scrolling cannot forget an in-flight run.
  const observedInFlight = useMemo(
    () => (firstUseKey ? new Map<string, string>() : empty.observedInFlight),
    [firstUseKey],
  );
  const index = useMemo(
    () =>
      enabled
        ? {
            enabled,
            firstUseAt,
            observedInFlight,
            ...indexSidebarSchedules(data ?? []),
          }
        : empty,
    [enabled, firstUseAt, observedInFlight, data],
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
  const { enabled, byThread, firstUseAt, observedInFlight } =
    useContext(ScheduleContext);
  const selected = resolveSidebarStatus(
    enabled ? thread.execution_status : undefined,
    byThread.get(thread.thread_id),
    thread.execution_created_at,
  );
  const { state, revision, createdAt } = selected;
  const executionTime = Date.parse(createdAt ?? "");
  const executionKey = createdAt
    ? JSON.stringify(["id" in selected ? selected.id : null, createdAt])
    : null;
  // Skip historical results, but keep the outcome of a pre-existing live run.
  const observe =
    Number.isFinite(firstUseAt) &&
    executionTime < firstUseAt &&
    (state === "queued" || state === "running" || state === "waiting");
  useEffect(() => {
    if (observe && executionKey) {
      observedInFlight.set(thread.thread_id, executionKey);
    }
  }, [observe, executionKey, observedInFlight, thread.thread_id]);

  const announce =
    executionTime >= firstUseAt ||
    (executionKey !== null &&
      observedInFlight.get(thread.thread_id) === executionKey);
  const result =
    isSidebarResult(state) && announce ? `${state}:${revision}` : null;
  const key =
    userId && result
      ? `deerflow.sidebar-result-viewed.${JSON.stringify([userId, thread.thread_id])}`
      : null;
  const viewed = useSyncExternalStore(
    key ? subscribeToViewedResults : noSubscription,
    () => key !== null && readSidebarValue(key) === result,
    () => false,
  );

  const markViewed = useCallback(() => {
    if (!key || !result || readSidebarValue(key) === result) return;
    writeSidebarValue(key, result);
  }, [key, result]);

  // Hide the active row's result immediately and remember it when navigating away.
  const autoViewed = isActive && result !== null;
  useEffect(() => {
    if (autoViewed) markViewed();
  }, [autoViewed, markViewed]);

  return {
    state: isSidebarResult(state) && !result ? null : state,
    viewed: viewed || autoViewed,
    markViewed,
  };
}

export function useSidebarSchedules() {
  return useContext(ScheduleContext);
}
