"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { toast } from "sonner";

import type { ComputerSessionStatus } from "@/core/computer/api";
import {
  useCloseComputerSession,
  useComputerSession,
  useRefreshComputerSession,
} from "@/core/computer/hooks";
import { useI18n } from "@/core/i18n/hooks";

import { useComputerStream, type ComputerStream } from "./use-computer-stream";

export interface ComputerViewContextValue {
  threadId: string;
  /** Null until the first status read succeeds. */
  session: ComputerSessionStatus | null;
  /** Epoch milliseconds of the status read `session` came from. */
  sessionUpdatedAt: number;
  /** A session is active and the Gateway offers its live stream. */
  liveAvailable: boolean;
  stream: ComputerStream;
  expanded: boolean;
  setExpanded: (expanded: boolean) => void;
  /** Expand the live panel and scroll it into view. */
  showPanel: () => void;
  /** Open the live view and ask for human control once it is connected. */
  requestTakeover: () => void;
  release: () => Promise<boolean>;
  registerPanel: (element: HTMLElement | null) => void;
  endSession: () => Promise<boolean>;
  ending: boolean;
}

const ComputerViewContext = createContext<ComputerViewContextValue | null>(
  null,
);

/**
 * Shares one desktop session view per thread between the live panel and the
 * takeover card. The Gateway allows a single viewer per session, so a second
 * socket from the same page would be refused.
 *
 * `enabled` is false for surfaces that must not attach (the sidecar, static
 * builds) and for threads without Computer Use activity. Then no controller is
 * mounted: no status request, no socket, and the context reads null. The
 * controller is a sibling of `children`, so enabling it later never remounts
 * the conversation.
 */
export function ComputerViewProvider({
  threadId,
  enabled,
  activityKey,
  children,
}: {
  threadId: string;
  enabled: boolean;
  activityKey: number;
  children: ReactNode;
}) {
  const [value, setValue] = useState<ComputerViewContextValue | null>(null);
  const current = enabled && value?.threadId === threadId ? value : null;
  return (
    <ComputerViewContext.Provider value={current}>
      {enabled ? (
        <ComputerViewController
          key={threadId}
          activityKey={activityKey}
          threadId={threadId}
          onValue={setValue}
        />
      ) : null}
      {children}
    </ComputerViewContext.Provider>
  );
}

function ComputerViewController({
  threadId,
  activityKey,
  onValue,
}: {
  threadId: string;
  activityKey: number;
  onValue: (value: ComputerViewContextValue | null) => void;
}) {
  const { t } = useI18n();
  const sessionQuery = useComputerSession(threadId, {
    enabled: true,
    activityKey,
  });
  const session = sessionQuery.data ?? null;
  const liveAvailable = Boolean(session?.active && session.streamAvailable);
  // Keyed by thread, so a different thread starts expanded again.
  const [expanded, setExpanded] = useState(true);

  const refreshSession = useRefreshComputerSession(threadId);
  const handleSessionChanged = useCallback(() => {
    void refreshSession();
  }, [refreshSession]);
  const stream = useComputerStream(
    threadId,
    liveAvailable && expanded,
    handleSessionChanged,
  );

  const panelRef = useRef<HTMLElement | null>(null);
  const registerPanel = useCallback((element: HTMLElement | null) => {
    panelRef.current = element;
  }, []);

  // A takeover asked for before the socket is ready is sent after `hello`.
  const takeoverIntentRef = useRef(false);
  const { status, controller } = stream.state;
  const { requestTakeover: requestStreamTakeover, reconnect: reconnectStream } =
    stream;
  const retrying = stream.retrying;
  useEffect(() => {
    if (!takeoverIntentRef.current) {
      return;
    }
    // A failed connection that has stopped retrying abandons the intent, so a
    // later Reconnect to watch never takes control the user did not ask for.
    if (
      !liveAvailable ||
      !expanded ||
      status === "ended" ||
      (status === "closed" && !retrying)
    ) {
      takeoverIntentRef.current = false;
      return;
    }
    if (status === "open" && controller !== null) {
      takeoverIntentRef.current = false;
      requestStreamTakeover();
    }
  }, [
    controller,
    expanded,
    liveAvailable,
    requestStreamTakeover,
    retrying,
    status,
  ]);

  const showPanel = useCallback(() => {
    setExpanded(true);
    panelRef.current?.scrollIntoView?.({
      block: "nearest",
      behavior: "smooth",
    });
  }, [setExpanded]);

  const requestTakeover = useCallback(() => {
    showPanel();
    if (!liveAvailable) {
      return;
    }
    if (status === "open" && controller !== null) {
      requestStreamTakeover();
      return;
    }
    takeoverIntentRef.current = true;
    if (status === "ended" || (status === "closed" && !retrying)) {
      // An explicit takeover is worth a fresh connection attempt.
      reconnectStream();
    }
  }, [
    controller,
    liveAvailable,
    reconnectStream,
    requestStreamTakeover,
    retrying,
    showPanel,
    status,
  ]);

  const releaseStream = stream.release;
  const release = useCallback(() => {
    takeoverIntentRef.current = false;
    return releaseStream();
  }, [releaseStream]);

  const closeSession = useCloseComputerSession(threadId);
  const closeSessionAsync = closeSession.mutateAsync;
  const endSession = useCallback(async () => {
    try {
      await closeSessionAsync();
      toast.success(t.computerUse.panel.sessionEndedToast);
      return true;
    } catch (error) {
      toast.error(
        error instanceof Error ? error.message : t.computerUse.panel.endFailed,
      );
      return false;
    }
  }, [closeSessionAsync, t]);

  const value = useMemo<ComputerViewContextValue>(
    () => ({
      threadId,
      session,
      sessionUpdatedAt: sessionQuery.dataUpdatedAt,
      liveAvailable,
      stream,
      expanded,
      setExpanded,
      showPanel,
      requestTakeover,
      release,
      registerPanel,
      endSession,
      ending: closeSession.isPending,
    }),
    [
      closeSession.isPending,
      endSession,
      expanded,
      liveAvailable,
      registerPanel,
      release,
      requestTakeover,
      session,
      sessionQuery.dataUpdatedAt,
      setExpanded,
      showPanel,
      stream,
      threadId,
    ],
  );

  useEffect(() => {
    onValue(value);
  }, [onValue, value]);
  useEffect(() => () => onValue(null), [onValue]);

  return null;
}

export function useMaybeComputerView(): ComputerViewContextValue | null {
  return useContext(ComputerViewContext);
}

/**
 * True while this browser controls the desktop. Pointer input over the live
 * frame then goes to the desktop, so overlays such as the conversation's
 * scroll-to-bottom button must step aside.
 */
export function useComputerHeldByYou(): boolean {
  const state = useContext(ComputerViewContext)?.stream.state;
  return state?.status === "open" && state.you;
}
