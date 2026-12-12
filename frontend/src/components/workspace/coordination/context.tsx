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

import {
  workerDisplayTitle,
  type TaskSummary,
  type WorkerReference,
} from "@/core/coordination";
import { useI18n } from "@/core/i18n/hooks";

type ReferenceHandler = (
  worker: WorkerReference,
  closeForReference?: (restoreFocus: () => void) => void,
) => void;

type WorkerPanel = {
  open: boolean;
  selectedTaskId: string | null;
  tasks: readonly TaskSummary[];
  openTask: (taskId: string) => void;
  close: () => void;
  canReference: boolean;
  allowWorkerReferences: boolean;
  claimMissingReceipt: (taskId: string) => boolean;
  referenceClosing: boolean;
  onCloseAutoFocus: (event: Event) => void;
  referenceTask: (
    taskId: string,
    options?: { title?: string; workerThreadId?: string },
  ) => void;
  registerReferenceTarget: (handler: ReferenceHandler | null) => void;
};

const WorkerPanelContext = createContext<WorkerPanel | null>(null);

export function WorkerPanelProvider({
  tasks,
  onOpen,
  allowWorkerReferences = true,
  closeOnReference = false,
  children,
}: {
  tasks: readonly TaskSummary[];
  onOpen: () => void;
  allowWorkerReferences?: boolean;
  closeOnReference?: boolean;
  children: ReactNode;
}) {
  const { t } = useI18n();
  const missingReceipts = useRef(new Set<string>());
  const claimMissingReceipt = useCallback((taskId: string) => {
    if (missingReceipts.current.has(taskId)) return false;
    missingReceipts.current.add(taskId);
    return true;
  }, []);
  const referenceTarget = useRef<ReferenceHandler | null>(null);
  const [canReference, setCanReference] = useState(false);
  const registerReferenceTarget = useCallback(
    (handler: ReferenceHandler | null) => {
      referenceTarget.current = handler;
      setCanReference(Boolean(handler));
    },
    [],
  );
  const [open, setOpen] = useState(false);
  const [referenceClosing, setReferenceClosing] = useState(false);
  const restoreReferenceFocus = useRef<(() => void) | null>(null);
  const onCloseAutoFocus = useCallback((event: Event) => {
    const restore = restoreReferenceFocus.current;
    if (restore) {
      restoreReferenceFocus.current = null;
      event.preventDefault();
      restore();
    }
  }, []);
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const openTask = useCallback(
    (taskId: string) => {
      onOpen();
      setReferenceClosing(false);
      setSelectedTaskId(taskId);
      setOpen(true);
    },
    [onOpen],
  );
  const close = useCallback(() => setOpen(false), []);
  const referenceTask = useCallback<WorkerPanel["referenceTask"]>(
    (taskId, options) => {
      const handler = referenceTarget.current;
      if (!allowWorkerReferences || !handler) return;
      const item = tasks.find(({ task }) => task.id === taskId);
      handler(
        {
          taskId,
          title:
            options?.title ??
            (item
              ? workerDisplayTitle(item, t.pages.untitled)
              : t.pages.untitled),
          workerThreadId:
            options?.workerThreadId ?? item?.assignment?.thread_id,
        },
        closeOnReference && open
          ? (restoreFocus) => {
              restoreReferenceFocus.current = restoreFocus;
              setReferenceClosing(true);
              close();
            }
          : undefined,
      );
    },
    [
      allowWorkerReferences,
      close,
      closeOnReference,
      open,
      t.pages.untitled,
      tasks,
    ],
  );
  const value = useMemo(
    () => ({
      open,
      selectedTaskId,
      tasks,
      openTask,
      close,
      canReference: allowWorkerReferences && canReference,
      allowWorkerReferences,
      claimMissingReceipt,
      referenceClosing,
      onCloseAutoFocus,
      referenceTask,
      registerReferenceTarget,
    }),
    [
      open,
      selectedTaskId,
      tasks,
      openTask,
      close,
      canReference,
      allowWorkerReferences,
      claimMissingReceipt,
      referenceClosing,
      onCloseAutoFocus,
      referenceTask,
      registerReferenceTarget,
    ],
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
