/**
 * Wire protocol of `/api/threads/{thread_id}/computer/stream`.
 *
 * The shapes mirror `backend/app/gateway/routers/computer.py` and the protocol
 * table in `docs/guide/computer-use.md`. Server messages are untrusted input:
 * every field is narrowed before use, and an unknown or malformed message is
 * dropped instead of guessed at.
 */

export type ComputerController = "idle" | "agent" | "human";

export type ComputerInputRejection =
  | "CONTROLLER_BUSY"
  | "NOT_CONTROLLER"
  | "NO_FRAME"
  | "INVALID"
  | "BACKEND_ERROR"
  | "UNSUPPORTED";

export type ComputerModifier = "cmd" | "ctrl" | "alt" | "shift";
export type ComputerMouseButton = "left" | "right" | "middle";
export type ComputerScrollDirection = "up" | "down" | "left" | "right";

export type ComputerServerMessage =
  | {
      type: "hello";
      backend: string | null;
      controller: ComputerController;
      humanInput: boolean;
      leaseExpiresInSeconds: number | null;
      takeoverRequested: boolean;
      takeoverReason: string | null;
    }
  | { type: "frame_format"; mime: string }
  | { type: "control"; controller: ComputerController; you: boolean }
  | { type: "takeover_requested"; reason: string }
  | { type: "takeover_cleared" }
  | { type: "input_rejected"; reason: ComputerInputRejection }
  | { type: "closed"; reason: string };

export type ComputerClientMessage =
  | { type: "takeover" }
  | { type: "release" }
  | {
      type: "click";
      nx: number;
      ny: number;
      button: ComputerMouseButton;
      count: number;
    }
  | {
      type: "scroll";
      nx: number;
      ny: number;
      direction: ComputerScrollDirection;
      amount: number;
    }
  | { type: "key"; key: string; modifiers: ComputerModifier[] }
  | { type: "text"; text: string };

/** Input events forwarded to the desktop; takeover and release are separate. */
export type ComputerInputMessage = Extract<
  ComputerClientMessage,
  { type: "click" | "scroll" | "key" | "text" }
>;

/** Close code the Gateway sends after `{"type": "closed"}` when a session ends. */
export const COMPUTER_STREAM_SESSION_ENDED_CODE = 4410;

/** Server-side limits, enforced again by the Gateway. */
export const COMPUTER_KEY_MAX_LENGTH = 32;
export const COMPUTER_TEXT_MAX_LENGTH = 2000;
export const COMPUTER_SCROLL_MAX_AMOUNT = 20;
export const COMPUTER_CLICK_MAX_COUNT = 3;
/**
 * Largest local paste typed into the desktop, sent as protocol-sized `text`
 * messages. It stays well below the Gateway's 64 pending human inputs.
 */
export const COMPUTER_PASTE_MAX_LENGTH = 10 * COMPUTER_TEXT_MAX_LENGTH;

const MODIFIER_ORDER: readonly ComputerModifier[] = [
  "cmd",
  "ctrl",
  "alt",
  "shift",
];

/** Frame MIME types the panel renders; anything else falls back to PNG. */
const RENDERABLE_FRAME_MIME_TYPES = new Set([
  "image/png",
  "image/jpeg",
  "image/webp",
]);

const INPUT_REJECTIONS = new Set<string>([
  "CONTROLLER_BUSY",
  "NOT_CONTROLLER",
  "NO_FRAME",
  "INVALID",
  "BACKEND_ERROR",
  "UNSUPPORTED",
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isController(value: unknown): value is ComputerController {
  return value === "idle" || value === "agent" || value === "human";
}

function nonEmptyStringOrNull(value: unknown): string | null {
  return typeof value === "string" && value.trim().length > 0 ? value : null;
}

function finiteNonNegativeOrNull(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? Math.floor(value)
    : null;
}

/** Parse one text frame of the stream, or return null for anything unknown. */
export function parseComputerServerMessage(
  raw: string,
): ComputerServerMessage | null {
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!isRecord(value) || typeof value.type !== "string") {
    return null;
  }
  switch (value.type) {
    case "hello": {
      if (!isController(value.controller)) {
        return null;
      }
      const takeoverReason = nonEmptyStringOrNull(value.takeover_reason);
      return {
        type: "hello",
        backend: nonEmptyStringOrNull(value.backend),
        controller: value.controller,
        humanInput: value.human_input === true,
        leaseExpiresInSeconds: finiteNonNegativeOrNull(
          value.lease_expires_in_seconds,
        ),
        takeoverRequested:
          value.takeover_requested === true || takeoverReason !== null,
        takeoverReason,
      };
    }
    case "frame_format":
      return typeof value.mime === "string"
        ? { type: "frame_format", mime: value.mime }
        : null;
    case "control":
      return isController(value.controller) && typeof value.you === "boolean"
        ? { type: "control", controller: value.controller, you: value.you }
        : null;
    case "takeover_requested": {
      const reason = nonEmptyStringOrNull(value.reason);
      return reason ? { type: "takeover_requested", reason } : null;
    }
    case "takeover_cleared":
      return { type: "takeover_cleared" };
    case "input_rejected":
      return typeof value.reason === "string" &&
        INPUT_REJECTIONS.has(value.reason)
        ? {
            type: "input_rejected",
            reason: value.reason as ComputerInputRejection,
          }
        : null;
    case "closed":
      return {
        type: "closed",
        reason: typeof value.reason === "string" ? value.reason : "",
      };
    default:
      return null;
  }
}

/** The MIME type a binary frame is wrapped in, defaulting to PNG. */
export function renderableFrameMime(mime: string | null | undefined): string {
  const normalized = mime?.split(";", 1)[0]?.trim().toLowerCase() ?? "";
  return RENDERABLE_FRAME_MIME_TYPES.has(normalized) ? normalized : "image/png";
}

function clampUnit(value: number) {
  if (!Number.isFinite(value)) {
    return 0;
  }
  return Math.min(1, Math.max(0, value));
}

function clampInteger(value: number, min: number, max: number) {
  if (!Number.isFinite(value)) {
    return min;
  }
  return Math.min(max, Math.max(min, Math.round(value)));
}

export function buildClickMessage(
  point: { nx: number; ny: number },
  button: ComputerMouseButton = "left",
  count = 1,
): ComputerInputMessage {
  return {
    type: "click",
    nx: clampUnit(point.nx),
    ny: clampUnit(point.ny),
    button,
    count: clampInteger(count, 1, COMPUTER_CLICK_MAX_COUNT),
  };
}

export function buildScrollMessage(
  point: { nx: number; ny: number },
  direction: ComputerScrollDirection,
  amount: number,
): ComputerInputMessage {
  return {
    type: "scroll",
    nx: clampUnit(point.nx),
    ny: clampUnit(point.ny),
    direction,
    amount: clampInteger(amount, 1, COMPUTER_SCROLL_MAX_AMOUNT),
  };
}

/** Build a key message, or null when the key cannot be sent as one. */
export function buildKeyMessage(
  key: string,
  modifiers: Iterable<ComputerModifier> = [],
): ComputerInputMessage | null {
  if (key.length < 1 || key.length > COMPUTER_KEY_MAX_LENGTH) {
    return null;
  }
  const unique = new Set(modifiers);
  return {
    type: "key",
    key,
    // The Gateway rejects duplicates; a stable order keeps tests readable.
    modifiers: MODIFIER_ORDER.filter((modifier) => unique.has(modifier)),
  };
}

/**
 * Split text into protocol-sized `text` messages without breaking a surrogate
 * pair. Returns an empty list for empty text.
 */
export function buildTextMessages(text: string): ComputerInputMessage[] {
  const messages: ComputerInputMessage[] = [];
  let chunk = "";
  for (const char of text) {
    if (chunk.length + char.length > COMPUTER_TEXT_MAX_LENGTH) {
      messages.push({ type: "text", text: chunk });
      chunk = "";
    }
    chunk += char;
  }
  if (chunk) {
    messages.push({ type: "text", text: chunk });
  }
  return messages;
}
