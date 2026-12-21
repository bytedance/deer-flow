import {
  buildKeyMessage,
  COMPUTER_SCROLL_MAX_AMOUNT,
  type ComputerInputMessage,
  type ComputerModifier,
  type ComputerScrollDirection,
} from "./protocol";

/**
 * Browser `KeyboardEvent.key` names mapped to the key names the desktop driver
 * accepts (`return`, `tab`, `escape`, arrows, `space`, `delete`, `home`, `end`,
 * `pageup`, `pagedown`, `f1`-`f12`). Keys without a driver name are not sent.
 * `Backspace` maps to `delete`, the driver's name for the backspace key.
 */
const NAMED_KEYS: Readonly<Record<string, string>> = {
  Enter: "return",
  Tab: "tab",
  Escape: "escape",
  Backspace: "delete",
  ArrowUp: "up",
  ArrowDown: "down",
  ArrowLeft: "left",
  ArrowRight: "right",
  Home: "home",
  End: "end",
  PageUp: "pageup",
  PageDown: "pagedown",
  F1: "f1",
  F2: "f2",
  F3: "f3",
  F4: "f4",
  F5: "f5",
  F6: "f6",
  F7: "f7",
  F8: "f8",
  F9: "f9",
  F10: "f10",
  F11: "f11",
  F12: "f12",
};

export interface ComputerKeyContext {
  /** This client holds human control of the desktop. */
  controlling: boolean;
  /** Focus is on a local editable element; keep the key local. */
  editableTarget: boolean;
  /** An IME composition is active; the key belongs to the composer. */
  composing: boolean;
  key: string;
  metaKey: boolean;
  ctrlKey: boolean;
  altKey: boolean;
  shiftKey: boolean;
}

export type ComputerKeyDecision =
  | { kind: "send"; message: ComputerInputMessage }
  /** Shift+Escape moves focus out of the desktop instead of forwarding. */
  | { kind: "leave" }
  /** Let the browser raise a `paste` event that carries the local clipboard. */
  | { kind: "paste" };

function modifiersOf(ctx: ComputerKeyContext): ComputerModifier[] {
  const modifiers: ComputerModifier[] = [];
  if (ctx.metaKey) modifiers.push("cmd");
  if (ctx.ctrlKey) modifiers.push("ctrl");
  if (ctx.altKey) modifiers.push("alt");
  if (ctx.shiftKey) modifiers.push("shift");
  return modifiers;
}

function isSingleCharacter(key: string) {
  return [...key].length === 1;
}

/**
 * Decide how a keydown maps to desktop input, or null to leave it alone.
 *
 * Pure so the forwarding policy, including the IME guard and the keyboard
 * escape hatch, is testable without a DOM.
 */
export function decideComputerKeyInput(
  ctx: ComputerKeyContext,
): ComputerKeyDecision | null {
  if (!ctx.controlling || ctx.editableTarget || ctx.composing) {
    return null;
  }
  const commandLike = ctx.metaKey || ctx.ctrlKey;
  if (ctx.key === "Escape" && ctx.shiftKey && !commandLike && !ctx.altKey) {
    return { kind: "leave" };
  }
  if (commandLike && !ctx.altKey && ctx.key.toLowerCase() === "v") {
    return { kind: "paste" };
  }
  // Own properties only: "constructor" must not resolve to Object's member.
  const named = Object.hasOwn(NAMED_KEYS, ctx.key)
    ? NAMED_KEYS[ctx.key]
    : undefined;
  if (named !== undefined) {
    const message = buildKeyMessage(named, modifiersOf(ctx));
    return message ? { kind: "send", message } : null;
  }
  if (!isSingleCharacter(ctx.key)) {
    // Modifier-only presses, dead keys and unnamed keys are not forwarded.
    return null;
  }
  if (commandLike) {
    const key = ctx.key === " " ? "space" : ctx.key.toLowerCase();
    const message = buildKeyMessage(key, modifiersOf(ctx));
    return message ? { kind: "send", message } : null;
  }
  // Printable input, including Shift and Option compositions, is sent as the
  // character the local keyboard produced.
  return { kind: "send", message: { type: "text", text: ctx.key } };
}

export interface ContainedImageGeometry {
  rect: { left: number; top: number; width: number; height: number };
  naturalWidth: number;
  naturalHeight: number;
}

/**
 * Map a pointer position to normalized frame coordinates for an image drawn
 * with `object-contain`, or null when it falls in the letterbox bars.
 */
export function normalizeContainedPoint(
  geometry: ContainedImageGeometry,
  clientX: number,
  clientY: number,
): { nx: number; ny: number } | null {
  const { rect, naturalWidth, naturalHeight } = geometry;
  if (!rect.width || !rect.height || !naturalWidth || !naturalHeight) {
    return null;
  }
  const scale = Math.min(
    rect.width / naturalWidth,
    rect.height / naturalHeight,
  );
  const contentWidth = naturalWidth * scale;
  const contentHeight = naturalHeight * scale;
  const offsetX = (rect.width - contentWidth) / 2;
  const offsetY = (rect.height - contentHeight) / 2;
  const px = clientX - rect.left - offsetX;
  const py = clientY - rect.top - offsetY;
  if (px < 0 || py < 0 || px > contentWidth || py > contentHeight) {
    return null;
  }
  return { nx: px / contentWidth, ny: py / contentHeight };
}

/** Pixels of wheel travel that make one scroll line on the desktop. */
export const COMPUTER_SCROLL_PIXELS_PER_LINE = 40;

/** Normalize a wheel delta to pixels (line and page modes included). */
export function wheelDeltaToPixels(delta: number, deltaMode: number): number {
  if (deltaMode === 1) return delta * 16;
  if (deltaMode === 2) return delta * 800;
  return delta;
}

/**
 * Convert accumulated wheel pixels into one scroll step along the dominant
 * axis. Returns the step and the pixels it consumed, or null below one line.
 * A step consumes all travel on the other axis, so jitter there cannot build
 * up into a spurious sideways scroll.
 */
export function wheelToScrollStep(
  dx: number,
  dy: number,
): {
  direction: ComputerScrollDirection;
  amount: number;
  consumedX: number;
  consumedY: number;
} | null {
  const vertical = Math.abs(dy) >= Math.abs(dx);
  const travel = vertical ? dy : dx;
  const lines = Math.trunc(Math.abs(travel) / COMPUTER_SCROLL_PIXELS_PER_LINE);
  if (lines < 1) {
    return null;
  }
  const amount = Math.min(lines, COMPUTER_SCROLL_MAX_AMOUNT);
  const consumed = Math.sign(travel) * amount * COMPUTER_SCROLL_PIXELS_PER_LINE;
  const direction: ComputerScrollDirection = vertical
    ? travel > 0
      ? "down"
      : "up"
    : travel > 0
      ? "right"
      : "left";
  return {
    direction,
    amount,
    consumedX: vertical ? dx : consumed,
    consumedY: vertical ? consumed : dy,
  };
}
