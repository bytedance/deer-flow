"use client";

import type { Message } from "@langchain/langgraph-sdk";
import { useParams } from "next/navigation";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useSyncExternalStore,
  type ReactNode,
} from "react";

import { useSidebar } from "@/components/ui/sidebar";
import { useAuth } from "@/core/auth/AuthProvider";
import { hasPermission } from "@/core/auth/permissions";
import { useThreadActivityFeature } from "@/core/features/hooks";
import { getMessageRunId } from "@/core/messages/run-duration";
import type { ScheduledTaskEvent } from "@/core/scheduled-tasks/events";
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

export function WorkspaceSidebarScheduleProvider({
  children,
}: {
  children: ReactNode;
}) {
  const { sidebarRunStatus } = useThreadActivityFeature();
  const { isMobile, open, openMobile } = useSidebar();
  const { thread_id: threadId } = useParams<{ thread_id?: string }>();
  const sidebarOpen = isMobile ? openMobile : open;
  return (
    <SidebarScheduleProvider
      enabled={sidebarRunStatus}
      loadSchedules={sidebarOpen || (!!threadId && threadId !== "new")}
    >
      {children}
    </SidebarScheduleProvider>
  );
}

export function SidebarScheduleProvider({
  children,
  enabled: featureEnabled,
  loadSchedules = true,
}: {
  children: ReactNode;
  enabled: boolean;
  loadSchedules?: boolean;
}) {
  const { user } = useAuth();
  const enabled =
    featureEnabled &&
    !!user &&
    hasPermission(user, "threads:read") &&
    !isStaticWebsiteOnly();
  // One list serves the visible sidebar and the open chat, even if its row
  // is unmounted. Do not poll an empty list.
  const { data } = useScheduledTasks({
    enabled: enabled && loadSchedules,
    pollWhenEmpty: false,
  });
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
  thread: AgentThread | undefined,
  userId: string | undefined,
) {
  const { enabled, byThread, nextRunThreads, firstUseAt, observedInFlight } =
    useContext(ScheduleContext);
  const threadId = thread?.thread_id;
  const selected = resolveSidebarStatus(
    enabled ? thread?.execution_status : undefined,
    threadId ? byThread.get(threadId) : undefined,
    thread?.execution_created_at,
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
    if (threadId && observe && executionKey) {
      observedInFlight.set(threadId, executionKey);
    }
  }, [observe, executionKey, observedInFlight, threadId]);

  const announce =
    executionTime >= firstUseAt ||
    (threadId !== undefined &&
      executionKey !== null &&
      observedInFlight.get(threadId) === executionKey);
  const result =
    isSidebarResult(state) && announce ? `${state}:${revision}` : null;
  const key =
    userId && threadId && result
      ? `deerflow.sidebar-result-viewed.${JSON.stringify([userId, threadId])}`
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

  return {
    state: isSidebarResult(state) && !result ? null : state,
    viewed,
    hasNextRunHere: threadId !== undefined && nextRunThreads.has(threadId),
    markViewed,
    selected,
  };
}

/** Acknowledge the displayed revision in the chat, not in a sidebar row. */
export function useMarkOpenSidebarResult(
  threadId: string | null,
  thread: AgentThread | null | undefined,
  ready: boolean,
  messages: readonly Message[],
  events?: readonly ScheduledTaskEvent[],
) {
  const { user } = useAuth();
  const current = thread?.thread_id === threadId ? thread : undefined;
  const { markViewed, selected } = useSidebarThreadStatus(current, user?.id);
  const schedule = "id" in selected ? selected : null;
  const runId = schedule ? schedule.run?.id : current?.execution_run_id;
  const lastMessageId = current?.values?.messages?.at(-1)?.id;
  const separateRun = schedule?.run?.separateThreadId;
  // Polling can report a result before history has rendered it. Match the
  // visible snapshot tail, or the lifecycle line for a distinct run chat.
  const displayedMessage = Boolean(
    runId &&
    lastMessageId &&
    messages.some(
      (message) =>
        message.id === lastMessageId && getMessageRunId(message) === runId,
    ),
  );
  const displayedEvent = Boolean(
    schedule &&
    separateRun &&
    separateRun !== threadId &&
    events?.some(
      (event) =>
        event.task_id === schedule.id &&
        event.run_thread_id === separateRun &&
        event.run_status === schedule.run?.outcome,
    ),
  );
  const displayed = ready && (displayedMessage || displayedEvent);
  useEffect(() => {
    if (displayed) markViewed();
  }, [displayed, markViewed]);
}

export function useSidebarSchedules() {
  return useContext(ScheduleContext);
}
