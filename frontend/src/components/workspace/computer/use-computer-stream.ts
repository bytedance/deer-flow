"use client";

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";

import { LatestBrowserFrameBuffer } from "@/components/workspace/browser-view/frame-buffer";
import { computerStreamURL } from "@/core/computer/api";
import {
  COMPUTER_STREAM_SESSION_ENDED_CODE,
  COMPUTER_TEXT_MAX_LENGTH,
  parseComputerServerMessage,
  type ComputerInputMessage,
} from "@/core/computer/protocol";
import {
  canRequestComputerTakeover,
  canSendComputerInput,
  computerStreamReducer,
  initialComputerStreamState,
  type ComputerStreamAction,
  type ComputerStreamClosedReason,
  type ComputerStreamState,
} from "@/core/computer/stream-state";

export const COMPUTER_HANDSHAKE_TIMEOUT_MS = 10_000;
export const COMPUTER_CONTROL_TIMEOUT_MS = 10_000;
const RECONNECT_BASE_DELAY_MS = 800;
const RECONNECT_MAX_DELAY_MS = 10_000;
export const COMPUTER_RECONNECT_MAX_ATTEMPTS = 6;
/**
 * Typed characters wait this long to join one `text` message. Every message is
 * one desktop round-trip, and the Gateway queues at most 64 of them.
 */
export const COMPUTER_TEXT_COALESCE_MS = 50;

export interface ComputerStream {
  state: ComputerStreamState;
  /** True while a bounded reconnect is scheduled after a failure. */
  retrying: boolean;
  /** Frame store; read it with `useComputerFrameUrl` where frames render. */
  frames: LatestBrowserFrameBuffer;
  /** Forward human input. Returns false unless this client holds control. */
  sendInput: (message: ComputerInputMessage) => boolean;
  /** Ask for human control. Returns false when nothing was sent. */
  requestTakeover: () => boolean;
  /** Wait for any pending grant and the Gateway's confirmation of release. */
  release: () => Promise<boolean>;
  /** Start a fresh connection attempt with a reset retry budget. */
  reconnect: () => void;
  dismissRejection: () => void;
}

/**
 * The live desktop WebSocket of one thread.
 *
 * The Gateway accepts one viewer per session, so the whole thread view shares
 * this hook through `ComputerViewProvider`. Every attempt has its own
 * handshake deadline and a bounded backoff; a retired attempt changes nothing.
 * The controller state lives in a ref that is updated synchronously, so input
 * stops the moment control is released, rejected or lost.
 *
 * Consecutive `text` input is coalesced for a few milliseconds. Any other input
 * or a release sends the buffered text first, so order is preserved; buffered
 * text is discarded when control or the connection is lost.
 */
export function useComputerStream(
  threadId: string,
  enabled: boolean,
  onSessionChanged?: () => void,
): ComputerStream {
  const [state, setState] = useState<ComputerStreamState>(
    initialComputerStreamState,
  );
  const stateRef = useRef(state);
  const apply = useCallback((action: ComputerStreamAction) => {
    const next = computerStreamReducer(stateRef.current, action);
    if (next !== stateRef.current) {
      stateRef.current = next;
      setState(next);
    }
  }, []);
  const [frames] = useState(() => new LatestBrowserFrameBuffer());
  const [retrying, setRetrying] = useState(false);
  const [generation, setGeneration] = useState(0);
  const reconnectAttemptRef = useRef(0);
  const socketRef = useRef<WebSocket | null>(null);
  const onSessionChangedRef = useRef(onSessionChanged);
  useEffect(() => {
    onSessionChangedRef.current = onSessionChanged;
  }, [onSessionChanged]);

  const send = useCallback((payload: object) => {
    const socket = socketRef.current;
    if (socket?.readyState !== WebSocket.OPEN) {
      return false;
    }
    socket.send(JSON.stringify(payload));
    return true;
  }, []);

  const textBufferRef = useRef<{ text: string; timer: number | null }>({
    text: "",
    timer: null,
  });

  const dropText = useCallback(() => {
    const buffer = textBufferRef.current;
    if (buffer.timer !== null) {
      window.clearTimeout(buffer.timer);
      buffer.timer = null;
    }
    buffer.text = "";
  }, []);

  const flushText = useCallback(() => {
    const text = textBufferRef.current.text;
    dropText();
    if (text && canSendComputerInput(stateRef.current)) {
      send({ type: "text", text });
    }
  }, [dropText, send]);

  const sendInput = useCallback(
    (message: ComputerInputMessage) => {
      if (!canSendComputerInput(stateRef.current)) {
        dropText();
        return false;
      }
      if (message.type !== "text") {
        flushText();
        return send(message);
      }
      if (socketRef.current?.readyState !== WebSocket.OPEN) {
        return false;
      }
      const buffer = textBufferRef.current;
      if (buffer.text.length + message.text.length > COMPUTER_TEXT_MAX_LENGTH) {
        flushText();
      }
      buffer.text += message.text;
      if (buffer.text.length >= COMPUTER_TEXT_MAX_LENGTH) {
        flushText();
      } else {
        buffer.timer ??= window.setTimeout(
          flushText,
          COMPUTER_TEXT_COALESCE_MS,
        );
      }
      return true;
    },
    [dropText, flushText, send],
  );

  const releaseRef = useRef<{
    confirmation: Promise<boolean>;
    finish: (confirmed: boolean) => void;
  } | null>(null);

  const requestTakeover = useCallback(() => {
    if (releaseRef.current || !canRequestComputerTakeover(stateRef.current)) {
      return false;
    }
    if (!send({ type: "takeover" })) {
      return false;
    }
    apply({ type: "takeover_sent" });
    return true;
  }, [apply, send]);

  const sendRelease = useCallback(() => {
    // Text typed just before Release still belongs to the desktop.
    flushText();
    apply({ type: "release_sent" });
    send({ type: "release" });
  }, [apply, flushText, send]);

  const dismissRejection = useCallback(() => {
    apply({ type: "dismiss_rejection" });
  }, [apply]);

  const reconnect = useCallback(() => {
    reconnectAttemptRef.current = 0;
    apply({ type: "reset" });
    setGeneration((value) => value + 1);
  }, [apply]);

  const release = useCallback(() => {
    // Done after clicking Release must wait for the same acknowledgement.
    if (releaseRef.current) return releaseRef.current.confirmation;
    const { you, takeoverPending } = stateRef.current;
    if (!you && !takeoverPending) return Promise.resolve(true);

    let resolve!: (confirmed: boolean) => void;
    const confirmation = new Promise<boolean>((done) => {
      resolve = done;
    });
    // Retire the socket so a stalled grant cannot arrive after a retry.
    const timer = window.setTimeout(reconnect, COMPUTER_CONTROL_TIMEOUT_MS);
    releaseRef.current = {
      confirmation,
      finish(confirmed) {
        window.clearTimeout(timer);
        releaseRef.current = null;
        resolve(confirmed);
      },
    };
    if (you) sendRelease();
    return confirmation;
  }, [reconnect, sendRelease]);

  useEffect(() => {
    // A different thread is a different session.
    apply({ type: "reset" });
    reconnectAttemptRef.current = 0;
  }, [apply, threadId]);

  useEffect(() => {
    if (!enabled) {
      reconnectAttemptRef.current = 0;
      setRetrying(false);
      frames.dispose();
      apply({ type: "reset" });
      return;
    }
    if (stateRef.current.status === "ended") {
      // The session is gone; only an explicit reconnect starts over.
      return;
    }

    let closedByEffect = false;
    let attemptClosed = false;
    let handshakeTimer: number | null = null;
    let reconnectTimer: number | null = null;
    let frameMime = stateRef.current.frameMime;

    apply({ type: "connecting" });
    setRetrying(false);
    const socket = new WebSocket(computerStreamURL(threadId));
    socket.binaryType = "blob";
    socketRef.current = socket;

    const clearHandshakeTimer = () => {
      if (handshakeTimer !== null) {
        window.clearTimeout(handshakeTimer);
        handshakeTimer = null;
      }
    };

    const closeSocket = () => {
      if (
        socket.readyState === WebSocket.CONNECTING ||
        socket.readyState === WebSocket.OPEN
      ) {
        socket.close();
      }
    };

    const scheduleReconnect = () => {
      if (closedByEffect || reconnectTimer !== null) {
        return;
      }
      const attempt = reconnectAttemptRef.current;
      if (attempt >= COMPUTER_RECONNECT_MAX_ATTEMPTS) {
        setRetrying(false);
        return;
      }
      const delay = Math.min(
        RECONNECT_BASE_DELAY_MS * 2 ** attempt,
        RECONNECT_MAX_DELAY_MS,
      );
      setRetrying(true);
      reconnectTimer = window.setTimeout(() => {
        reconnectTimer = null;
        reconnectAttemptRef.current += 1;
        setGeneration((value) => value + 1);
      }, delay);
    };

    const retire = () => {
      // Fence every callback before close() can emit another event.
      attemptClosed = true;
      releaseRef.current?.finish(false);
      dropText();
      clearHandshakeTimer();
      if (socketRef.current === socket) {
        socketRef.current = null;
      }
    };

    const failAttempt = (reason: ComputerStreamClosedReason) => {
      if (closedByEffect || attemptClosed) return;
      retire();
      apply({ type: "failed", reason });
      // The session may have ended or lost its stream; let the status decide
      // whether the retry still has a target.
      onSessionChangedRef.current?.();
      scheduleReconnect();
    };

    const endSession = () => {
      if (closedByEffect || attemptClosed) return;
      retire();
      frames.dispose();
      apply({
        type: "server",
        message: { type: "closed", reason: "SESSION_ENDED" },
        now: Date.now(),
      });
      setRetrying(false);
      onSessionChangedRef.current?.();
      closeSocket();
    };

    socket.onopen = () => {
      if (closedByEffect || attemptClosed) return;
      apply({ type: "open" });
    };

    socket.onmessage = (event: MessageEvent) => {
      if (closedByEffect || attemptClosed) return;
      if (event.data instanceof Blob) {
        frames.push(
          event.data.type === frameMime
            ? event.data
            : new Blob([event.data], { type: frameMime }),
        );
        return;
      }
      if (event.data instanceof ArrayBuffer) {
        frames.push(new Blob([event.data], { type: frameMime }));
        return;
      }
      if (typeof event.data !== "string") return;
      const message = parseComputerServerMessage(event.data);
      if (!message) return;
      if (message.type === "closed") {
        endSession();
        return;
      }
      const awaitingGrant = stateRef.current.takeoverPending;
      if (
        releaseRef.current &&
        message.type === "control" &&
        message.controller === "human" &&
        message.you
      ) {
        // A late grant goes straight back, without enabling human input.
        if (awaitingGrant) {
          apply({
            type: "server",
            message: { ...message, you: false },
            now: Date.now(),
          });
          sendRelease();
        }
        return;
      }
      apply({ type: "server", message, now: Date.now() });
      if (awaitingGrant && message.type === "input_rejected") {
        releaseRef.current?.finish(true);
      } else if (
        !awaitingGrant &&
        message.type === "control" &&
        message.controller !== "human"
      ) {
        releaseRef.current?.finish(true);
      }
      if (message.type === "hello") {
        // The Gateway can accept a socket but fail before starting the stream.
        clearHandshakeTimer();
        reconnectAttemptRef.current = 0;
      } else if (message.type === "frame_format") {
        frameMime = stateRef.current.frameMime;
      } else if (
        message.type === "takeover_requested" ||
        message.type === "takeover_cleared"
      ) {
        onSessionChangedRef.current?.();
      }
    };

    socket.onclose = (event?: CloseEvent) => {
      if (event?.code === COMPUTER_STREAM_SESSION_ENDED_CODE) {
        endSession();
        return;
      }
      failAttempt("connection_failed");
    };
    socket.onerror = () => failAttempt("connection_failed");

    handshakeTimer = window.setTimeout(() => {
      if (closedByEffect || attemptClosed) return;
      failAttempt("handshake_timeout");
      closeSocket();
    }, COMPUTER_HANDSHAKE_TIMEOUT_MS);

    return () => {
      closedByEffect = true;
      releaseRef.current?.finish(false);
      dropText();
      clearHandshakeTimer();
      if (reconnectTimer !== null) {
        window.clearTimeout(reconnectTimer);
      }
      if (socketRef.current === socket) {
        socketRef.current = null;
      }
      // Closing the socket is what releases human control on the Gateway.
      closeSocket();
    };
  }, [apply, dropText, enabled, frames, generation, sendRelease, threadId]);

  useEffect(() => () => frames.dispose(), [frames]);

  return useMemo(
    () => ({
      state,
      retrying,
      frames,
      sendInput,
      requestTakeover,
      release,
      reconnect,
      dismissRejection,
    }),
    [
      dismissRejection,
      frames,
      reconnect,
      release,
      requestTakeover,
      retrying,
      sendInput,
      state,
    ],
  );
}

/** Subscribe to the latest frame object URL of a stream. */
export function useComputerFrameUrl(frames: LatestBrowserFrameBuffer) {
  return useSyncExternalStore(frames.subscribe, frames.getSnapshot, () => null);
}
