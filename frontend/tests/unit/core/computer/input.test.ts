import { describe, expect, it } from "@rstest/core";

import {
  decideComputerKeyInput,
  normalizeContainedPoint,
  wheelDeltaToPixels,
  wheelToScrollStep,
  type ComputerKeyContext,
} from "@/core/computer/input";

function key(
  overrides: Partial<ComputerKeyContext> & { key: string },
): ComputerKeyContext {
  return {
    controlling: true,
    editableTarget: false,
    composing: false,
    metaKey: false,
    ctrlKey: false,
    altKey: false,
    shiftKey: false,
    ...overrides,
  };
}

describe("decideComputerKeyInput", () => {
  it("forwards nothing unless this client holds control", () => {
    expect(decideComputerKeyInput(key({ key: "a", controlling: false }))).toBe(
      null,
    );
    expect(
      decideComputerKeyInput(key({ key: "a", editableTarget: true })),
    ).toBeNull();
  });

  it("leaves IME composition keys, including a composing Enter, local", () => {
    expect(
      decideComputerKeyInput(key({ key: "Enter", composing: true })),
    ).toBeNull();
  });

  it("sends printable characters as text", () => {
    expect(decideComputerKeyInput(key({ key: "A", shiftKey: true }))).toEqual({
      kind: "send",
      message: { type: "text", text: "A" },
    });
    expect(decideComputerKeyInput(key({ key: " " }))).toEqual({
      kind: "send",
      message: { type: "text", text: " " },
    });
    // An Option composition is the character the keyboard produced.
    expect(decideComputerKeyInput(key({ key: "å", altKey: true }))).toEqual({
      kind: "send",
      message: { type: "text", text: "å" },
    });
  });

  it("maps named keys to the driver's key names with modifiers", () => {
    expect(decideComputerKeyInput(key({ key: "Enter" }))).toEqual({
      kind: "send",
      message: { type: "key", key: "return", modifiers: [] },
    });
    expect(decideComputerKeyInput(key({ key: "Backspace" }))).toEqual({
      kind: "send",
      message: { type: "key", key: "delete", modifiers: [] },
    });
    expect(decideComputerKeyInput(key({ key: "Tab", shiftKey: true }))).toEqual(
      {
        kind: "send",
        message: { type: "key", key: "tab", modifiers: ["shift"] },
      },
    );
    expect(
      decideComputerKeyInput(key({ key: "ArrowLeft", altKey: true })),
    ).toEqual({
      kind: "send",
      message: { type: "key", key: "left", modifiers: ["alt"] },
    });
    expect(decideComputerKeyInput(key({ key: "F5" }))).toEqual({
      kind: "send",
      message: { type: "key", key: "f5", modifiers: [] },
    });
  });

  it("sends command chords as keys with a lowercase key name", () => {
    expect(
      decideComputerKeyInput(key({ key: "A", metaKey: true, shiftKey: true })),
    ).toEqual({
      kind: "send",
      message: { type: "key", key: "a", modifiers: ["cmd", "shift"] },
    });
    expect(decideComputerKeyInput(key({ key: " ", ctrlKey: true }))).toEqual({
      kind: "send",
      message: { type: "key", key: "space", modifiers: ["ctrl"] },
    });
  });

  it("hands paste to the clipboard event instead of the remote clipboard", () => {
    expect(decideComputerKeyInput(key({ key: "v", metaKey: true }))).toEqual({
      kind: "paste",
    });
    expect(decideComputerKeyInput(key({ key: "V", ctrlKey: true }))).toEqual({
      kind: "paste",
    });
  });

  it("keeps Shift+Escape as the way out of keyboard capture", () => {
    expect(
      decideComputerKeyInput(key({ key: "Escape", shiftKey: true })),
    ).toEqual({ kind: "leave" });
    expect(decideComputerKeyInput(key({ key: "Escape" }))).toEqual({
      kind: "send",
      message: { type: "key", key: "escape", modifiers: [] },
    });
  });

  it("ignores modifier-only, dead and unnamed keys", () => {
    for (const name of ["Shift", "Meta", "Dead", "Unidentified", "Delete"]) {
      expect(decideComputerKeyInput(key({ key: name }))).toBeNull();
    }
    // Inherited object members are not key names.
    expect(decideComputerKeyInput(key({ key: "constructor" }))).toBeNull();
  });
});

describe("normalizeContainedPoint", () => {
  const geometry = {
    rect: { left: 10, top: 20, width: 400, height: 300 },
    naturalWidth: 1600,
    naturalHeight: 900,
  };

  it("maps against the letterboxed content box", () => {
    // 1600x900 in 400x300 scales to 400x225 with 37.5px bars above and below.
    expect(normalizeContainedPoint(geometry, 210, 20 + 37.5 + 112.5)).toEqual({
      nx: 0.5,
      ny: 0.5,
    });
    expect(normalizeContainedPoint(geometry, 10, 57.5)).toEqual({
      nx: 0,
      ny: 0,
    });
  });

  it("ignores the letterbox bars and an unloaded frame", () => {
    expect(normalizeContainedPoint(geometry, 210, 30)).toBeNull();
    expect(
      normalizeContainedPoint({ ...geometry, naturalWidth: 0 }, 210, 170),
    ).toBeNull();
  });
});

describe("wheel conversion", () => {
  it("normalizes line and page deltas to pixels", () => {
    expect(wheelDeltaToPixels(3, 0)).toBe(3);
    expect(wheelDeltaToPixels(3, 1)).toBe(48);
    expect(wheelDeltaToPixels(1, 2)).toBe(800);
  });

  it("emits whole lines along the dominant axis and keeps the remainder", () => {
    expect(wheelToScrollStep(0, 39)).toBeNull();
    expect(wheelToScrollStep(5, 100)).toEqual({
      direction: "down",
      amount: 2,
      consumedX: 5,
      consumedY: 80,
    });
    expect(wheelToScrollStep(-120, 10)).toEqual({
      direction: "left",
      amount: 3,
      consumedX: -120,
      consumedY: 10,
    });
    expect(wheelToScrollStep(0, -40_000)).toMatchObject({
      direction: "up",
      amount: 20,
      consumedY: -800,
    });
  });

  it("does not let off-axis jitter build into a sideways scroll", () => {
    let pendingX = 0;
    let pendingY = 0;
    const directions: string[] = [];
    // A vertical swipe with a little horizontal drift on every event.
    for (let event = 0; event < 40; event += 1) {
      pendingX += 9;
      pendingY += 30;
      const step = wheelToScrollStep(pendingX, pendingY);
      if (step) {
        directions.push(step.direction);
        pendingX -= step.consumedX;
        pendingY -= step.consumedY;
      }
    }
    expect(directions.length).toBeGreaterThan(0);
    expect(new Set(directions)).toEqual(new Set(["down"]));
  });
});
