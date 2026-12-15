"use client";

import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import type { TaskSummary } from "@/core/coordination";

type WorkerPanel = {
  open: boolean;
  selectedTaskId: string | null;
  tasks: readonly TaskSummary[];
  openTask: (taskId: string) => void;
  close: () => void;
  claimMissingReceipt: (taskId: string) => boolean;
};

const WorkerPanelContext = createContext<WorkerPanel | null>(null);

export function WorkerPanelProvider({
  tasks,
  onOpen,
  children,
}: {
  tasks: readonly TaskSummary[];
  onOpen: () => void;
  children: ReactNode;
}) {
  const missingReceipts = useRef(new Set<string>());
  const claimMissingReceipt = useCallback((taskId: string) => {
    if (missingReceipts.current.has(taskId)) return false;
    missingReceipts.current.add(taskId);
    return true;
  }, []);
  const [open, setOpen] = useState(false);
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const openTask = useCallback(
    (taskId: string) => {
      onOpen();
      setSelectedTaskId(taskId);
      setOpen(true);
    },
    [onOpen],
  );
  const close = useCallback(() => setOpen(false), []);
  const value = useMemo(
    () => ({
      open,
      selectedTaskId,
      tasks,
      openTask,
      close,
      claimMissingReceipt,
    }),
    [open, selectedTaskId, tasks, openTask, close, claimMissingReceipt],
  );

  return (
    <WorkerPanelContext.Provider value={value}>
      {children}
    </WorkerPanelContext.Provider>
  );
}

export function useMaybeWorkerPanel() {
  return useContext(WorkerPanelContext);
}

export function useWorkerPanel() {
  const panel = useMaybeWorkerPanel();
  if (!panel) throw new Error("WorkerPanelProvider is required");
  return panel;
}
