import type {
  ComputerController,
  ComputerInputRejection,
  ComputerServerMessage,
} from "./protocol";
import { renderableFrameMime } from "./protocol";

/**
 * `open` has a socket, `closed` lost it and may retry, and `ended` means the
 * Gateway reported the session gone; an ended stream never reconnects.
 */
export type ComputerStreamStatus =
  | "idle"
  | "connecting"
  | "open"
  | "closed"
  | "ended";

/**
 * WebSocket close and error events do not tell an auth, origin, capacity or
 * network refusal apart (the Gateway closes refused handshakes before accept),
 * so the client names only what it observed.
 */
export type ComputerStreamClosedReason =
  | "handshake_timeout"
  | "connection_failed";

export interface ComputerStreamRejection {
  reason: ComputerInputRejection;
  /** Increments per rejection so a repeated reason is announced again. */
  sequence: number;
}

export interface ComputerStreamState {
  status: ComputerStreamStatus;
  closedReason: ComputerStreamClosedReason | null;
  backend: string | null;
  /** Null until the server reports it on this connection. */
  controller: ComputerController | null;
  /** True only while this connection holds human control. */
  you: boolean;
  /** Whether the backend accepts takeover and human input at all. */
  humanInput: boolean;
  /** Epoch milliseconds, or null when the server did not report a lease. */
  leaseExpiresAt: number | null;
  takeoverRequested: boolean;
  takeoverReason: string | null;
  /** A takeover was sent and neither a grant nor a rejection has arrived. */
  takeoverPending: boolean;
  frameMime: string;
  rejection: ComputerStreamRejection | null;
}

export type ComputerStreamAction =
  | { type: "reset" }
  | { type: "connecting" }
  | { type: "open" }
  | { type: "failed"; reason: ComputerStreamClosedReason }
  | { type: "server"; message: ComputerServerMessage; now: number }
  | { type: "takeover_sent" }
  | { type: "release_sent" }
  | { type: "dismiss_rejection" };

export const initialComputerStreamState: ComputerStreamState = {
  status: "idle",
  closedReason: null,
  backend: null,
  controller: null,
  you: false,
  humanInput: false,
  leaseExpiresAt: null,
  takeoverRequested: false,
  takeoverReason: null,
  takeoverPending: false,
  frameMime: "image/png",
  rejection: null,
};

/** State that belongs to one connection and is void once it is gone. */
function withoutConnectionControl(
  state: ComputerStreamState,
): ComputerStreamState {
  // The Gateway releases human control when the viewer disconnects
  // (human -> idle), so a lost socket never keeps control on this client.
  return {
    ...state,
    controller: null,
    you: false,
    takeoverPending: false,
  };
}

export function computerStreamReducer(
  state: ComputerStreamState,
  action: ComputerStreamAction,
): ComputerStreamState {
  switch (action.type) {
    case "reset":
      return initialComputerStreamState;
    case "connecting":
      if (state.status === "ended") {
        return state;
      }
      return {
        ...withoutConnectionControl(state),
        status: "connecting",
        rejection: null,
      };
    case "open":
      if (state.status === "ended") {
        return state;
      }
      return { ...state, status: "open", closedReason: null };
    case "failed":
      if (state.status === "ended") {
        return state;
      }
      return {
        ...withoutConnectionControl(state),
        status: "closed",
        closedReason: action.reason,
      };
    case "takeover_sent":
      return state.status === "open"
        ? { ...state, takeoverPending: true, rejection: null }
        : state;
    case "release_sent":
      // Stop forwarding input at once; the server confirms with `control`.
      return { ...state, you: false, takeoverPending: false };
    case "dismiss_rejection":
      return state.rejection ? { ...state, rejection: null } : state;
    case "server":
      return applyServerMessage(state, action.message, action.now);
  }
}

function applyServerMessage(
  state: ComputerStreamState,
  message: ComputerServerMessage,
  now: number,
): ComputerStreamState {
  if (state.status === "ended") {
    return state;
  }
  switch (message.type) {
    case "hello":
      return {
        ...state,
        backend: message.backend,
        controller: message.controller,
        // A new connection never starts as the controller.
        you: false,
        humanInput: message.humanInput,
        leaseExpiresAt:
          message.leaseExpiresInSeconds === null
            ? null
            : now + message.leaseExpiresInSeconds * 1000,
        takeoverRequested: message.takeoverRequested,
        takeoverReason: message.takeoverReason,
      };
    case "frame_format":
      return { ...state, frameMime: renderableFrameMime(message.mime) };
    case "control": {
      const you = message.controller === "human" && message.you;
      return {
        ...state,
        controller: message.controller,
        you,
        takeoverPending: you ? false : state.takeoverPending,
      };
    }
    case "takeover_requested":
      return {
        ...state,
        takeoverRequested: true,
        takeoverReason: message.reason,
      };
    case "takeover_cleared":
      return { ...state, takeoverRequested: false, takeoverReason: null };
    case "input_rejected":
      return {
        ...state,
        takeoverPending: false,
        you: message.reason === "NOT_CONTROLLER" ? false : state.you,
        humanInput: message.reason === "UNSUPPORTED" ? false : state.humanInput,
        rejection: {
          reason: message.reason,
          sequence: (state.rejection?.sequence ?? 0) + 1,
        },
      };
    case "closed":
      return {
        ...withoutConnectionControl(state),
        status: "ended",
        closedReason: null,
        leaseExpiresAt: null,
        takeoverRequested: false,
        takeoverReason: null,
      };
  }
}

/** Human input is forwarded only while this client holds human control. */
export function canSendComputerInput(state: ComputerStreamState): boolean {
  return (
    state.status === "open" &&
    state.humanInput &&
    state.controller === "human" &&
    state.you
  );
}

/** Whether a takeover request is worth sending from this client right now. */
export function canRequestComputerTakeover(
  state: ComputerStreamState,
): boolean {
  return (
    state.status === "open" &&
    state.humanInput &&
    !state.takeoverPending &&
    !(state.controller === "human")
  );
}
