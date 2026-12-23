import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { ReactNode } from "react";

const mocks = rs.hoisted(() => ({
  view: null as unknown,
}));

rs.mock("@/components/workspace/computer/context", () => ({
  useMaybeComputerView: () => mocks.view,
}));

import { LatestBrowserFrameBuffer } from "@/components/workspace/browser-view/frame-buffer";
import {
  COMPUTER_CLICK_SETTLE_MS,
  COMPUTER_SCROLL_THROTTLE_MS,
  ComputerSessionPanel,
  formatComputerLease,
} from "@/components/workspace/computer/computer-session-panel";
import {
  COMPUTER_PASTE_MAX_LENGTH,
  type ComputerInputMessage,
} from "@/core/computer/protocol";
import {
  initialComputerStreamState,
  type ComputerStreamState,
} from "@/core/computer/stream-state";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";

const copy = enUS.computerUse.panel;

function fakeView(
  overrides: {
    stream?: Partial<ComputerStreamState>;
    session?: Record<string, unknown>;
    liveAvailable?: boolean;
    expanded?: boolean;
  } = {},
) {
  const sent: ComputerInputMessage[] = [];
  const frames = new LatestBrowserFrameBuffer();
  const view = {
    threadId: "thread-1",
    session: {
      active: true,
      backend: "remote_cua",
      scope: "full",
      controller: "idle",
      leaseExpiresInSeconds: 125,
      streamAvailable: true,
      takeoverRequested: false,
      takeoverReason: null,
      ...overrides.session,
    },
    sessionUpdatedAt: Date.now(),
    liveAvailable: overrides.liveAvailable ?? true,
    stream: {
      state: {
        ...initialComputerStreamState,
        status: "open",
        controller: "idle",
        humanInput: true,
        ...overrides.stream,
      },
      retrying: false,
      frames,
      sendInput: rs.fn((message: ComputerInputMessage) => {
        sent.push(message);
        return true;
      }),
      requestTakeover: rs.fn(() => true),
      release: rs.fn(),
      reconnect: rs.fn(),
      dismissRejection: rs.fn(),
    },
    expanded: overrides.expanded ?? true,
    setExpanded: rs.fn(),
    showPanel: rs.fn(),
    requestTakeover: rs.fn(),
    release: rs.fn(),
    registerPanel: rs.fn(),
    endSession: rs.fn(async () => true),
    ending: false,
  };
  return { view, sent, frames };
}

const controlling = { controller: "human", you: true } as const;

function withI18n(children: ReactNode) {
  return (
    <I18nContext.Provider
      value={{ locale: "en-US", setLocale: () => undefined, t: enUS }}
    >
      {children}
    </I18nContext.Provider>
  );
}

/** Render with a 1600x900 frame drawn into a 400x225 stage at the origin. */
function renderWithFrame(overrides: Parameters<typeof fakeView>[0] = {}) {
  const fake = fakeView(overrides);
  mocks.view = fake.view;
  fake.frames.replaceWithUrl("data:image/png;base64,AAAA");
  const result = render(withI18n(<ComputerSessionPanel />));
  const image = screen.queryByRole("img", { name: copy.frameAlt });
  if (image) {
    Object.defineProperty(image, "naturalWidth", { value: 1600 });
    Object.defineProperty(image, "naturalHeight", { value: 900 });
    image.getBoundingClientRect = () =>
      ({ left: 0, top: 0, width: 400, height: 225 }) as DOMRect;
  }
  return { ...fake, ...result, stage: screen.getByTestId("computer-stage") };
}

beforeEach(() => {
  mocks.view = null;
});

afterEach(() => {
  cleanup();
  rs.useRealTimers();
  rs.restoreAllMocks();
});

describe("ComputerSessionPanel", () => {
  it("renders nothing without an active session", () => {
    render(withI18n(<ComputerSessionPanel />));
    expect(screen.queryByTestId("computer-session-panel")).toBeNull();

    mocks.view = fakeView({ session: { active: false } }).view;
    render(withI18n(<ComputerSessionPanel />));
    expect(screen.queryByTestId("computer-session-panel")).toBeNull();
  });

  it("degrades to a clear unavailable state for the local driver", () => {
    mocks.view = fakeView({
      liveAvailable: false,
      session: { backend: "local_cua_driver", streamAvailable: false },
      stream: { status: "idle", controller: null },
    }).view;
    render(withI18n(<ComputerSessionPanel />));
    const unavailable = screen.getByTestId("computer-live-unavailable");
    expect(unavailable.textContent).toContain(copy.unavailableTitle);
    expect(unavailable.textContent).toContain(copy.unavailableLocal);
    expect(screen.queryByRole("button", { name: copy.takeOver })).toBeNull();
    expect(screen.queryByTestId("computer-stage")).toBeNull();
    // Ending the session still works without a stream.
    expect(screen.getByRole("button", { name: copy.endSession })).not.toBe(
      null,
    );
  });

  it("explains a disabled stream for a remote session", () => {
    mocks.view = fakeView({
      liveAvailable: false,
      session: { streamAvailable: false },
    }).view;
    render(withI18n(<ComputerSessionPanel />));
    expect(
      screen.getByTestId("computer-live-unavailable").textContent,
    ).toContain(copy.unavailableStream);
  });

  it("shows controller state, the lease and the takeover entry", () => {
    rs.useFakeTimers();
    rs.setSystemTime(new Date("2026-12-09T00:00:00Z"));
    const { view } = fakeView();
    mocks.view = view;
    render(withI18n(<ComputerSessionPanel />));
    expect(screen.getByTestId("computer-controller").textContent).toBe(
      copy.controller.idle,
    );
    expect(screen.getByText(copy.leaseRemaining("2:05"))).not.toBeNull();
    expect(screen.getByText(copy.takeOverHint)).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: copy.takeOver }));
    expect(view.requestTakeover).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: copy.endSession }));
    expect(view.endSession).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: copy.collapse }));
    expect(view.setExpanded).toHaveBeenCalledWith(false);
  });

  it("forwards no pointer or keyboard input without control", () => {
    const { stage, sent } = renderWithFrame();
    fireEvent.click(stage, { clientX: 200, clientY: 112, detail: 1 });
    fireEvent.contextMenu(stage, { clientX: 200, clientY: 112 });
    fireEvent.keyDown(stage, { key: "a" });
    expect(sent).toEqual([]);
    expect(stage.getAttribute("tabindex")).toBe("-1");
  });

  it("marks a view-only desktop and hides takeover", () => {
    mocks.view = fakeView({ stream: { humanInput: false } }).view;
    render(withI18n(<ComputerSessionPanel />));
    expect(screen.getByText(copy.viewOnly)).not.toBeNull();
    expect(screen.queryByRole("button", { name: copy.takeOver })).toBeNull();
  });

  it("joins a double click into one desktop click after it settles", () => {
    rs.useFakeTimers();
    const { stage, sent } = renderWithFrame({ stream: controlling });
    expect(screen.getByTestId("computer-controller").textContent).toBe(
      copy.controller.you,
    );

    fireEvent.click(stage, { clientX: 100, clientY: 56.25, detail: 1 });
    fireEvent.click(stage, { clientX: 100, clientY: 56.25, detail: 2 });
    expect(sent).toEqual([]);
    act(() => {
      void rs.advanceTimersByTime(COMPUTER_CLICK_SETTLE_MS);
    });
    expect(sent).toEqual([
      { type: "click", nx: 0.25, ny: 0.25, button: "left", count: 2 },
    ]);

    fireEvent.contextMenu(stage, { clientX: 400, clientY: 225 });
    expect(sent.at(-1)).toEqual({
      type: "click",
      nx: 1,
      ny: 1,
      button: "right",
      count: 1,
    });
  });

  it("sends a pending click before Enter or paste, without replaying it", () => {
    rs.useFakeTimers();
    const { stage, sent } = renderWithFrame({ stream: controlling });
    const clickField = () => {
      fireEvent.click(stage, { clientX: 100, clientY: 56.25, detail: 1 });
      act(() => {
        void rs.advanceTimersByTime(30);
      });
    };

    clickField();
    fireEvent.keyDown(stage, { key: "Enter" });
    clickField();
    fireEvent.paste(stage, { clipboardData: { getData: () => "pasted" } });
    act(() => {
      void rs.advanceTimersByTime(COMPUTER_CLICK_SETTLE_MS);
    });
    expect(sent).toEqual([
      { type: "click", nx: 0.25, ny: 0.25, button: "left", count: 1 },
      { type: "key", key: "return", modifiers: [] },
      { type: "click", nx: 0.25, ny: 0.25, button: "left", count: 1 },
      { type: "text", text: "pasted" },
    ]);
  });

  it("forwards keys while in control and keeps Shift+Escape as the way out", () => {
    const { stage, sent } = renderWithFrame({ stream: controlling });
    expect(document.activeElement).toBe(stage);
    expect(stage.getAttribute("role")).toBe("application");

    fireEvent.keyDown(stage, { key: "x" });
    fireEvent.keyDown(stage, { key: "Enter" });
    fireEvent.keyDown(stage, { key: "c", metaKey: true });
    expect(sent).toEqual([
      { type: "text", text: "x" },
      { type: "key", key: "return", modifiers: [] },
      { type: "key", key: "c", modifiers: ["cmd"] },
    ]);

    fireEvent.keyDown(stage, { key: "Escape", shiftKey: true });
    expect(sent).toHaveLength(3);
    expect(document.activeElement).toBe(
      screen.getByRole("button", { name: copy.release }),
    );
  });

  it("drops a pending click on loss of control", () => {
    rs.useFakeTimers();
    const { stage, sent, view, rerender } = renderWithFrame({
      stream: controlling,
    });
    fireEvent.click(stage, { clientX: 100, clientY: 56.25, detail: 1 });
    view.stream.state.you = false;
    rerender(withI18n(<ComputerSessionPanel />));
    fireEvent.keyDown(stage, { key: "Enter" });
    act(() => {
      void rs.advanceTimersByTime(COMPUTER_CLICK_SETTLE_MS);
    });
    expect(sent).toEqual([]);
  });

  it("flushes a click before scrolling and accumulates throttled wheel lines", () => {
    rs.useFakeTimers();
    const { stage, sent } = renderWithFrame({ stream: controlling });
    const wheel = (deltaY: number) =>
      act(() => {
        stage.dispatchEvent(
          new WheelEvent("wheel", {
            deltaY,
            clientX: 200,
            clientY: 112.5,
            bubbles: true,
            cancelable: true,
          }),
        );
      });

    fireEvent.click(stage, { clientX: 100, clientY: 56.25, detail: 1 });
    wheel(100);
    act(() => {
      void rs.advanceTimersByTime(0);
    });
    // happy-dom drops WheelEvent coordinates; point mapping has its own tests.
    expect(sent).toHaveLength(2);
    expect(sent[0]).toMatchObject({ type: "click" });
    expect(sent[1]).toMatchObject({
      type: "scroll",
      direction: "down",
      amount: 2,
    });

    // Three quick events within the throttle window become one step that
    // also carries the 20px left over from the first.
    wheel(40);
    wheel(40);
    wheel(40);
    expect(sent).toHaveLength(2);
    act(() => {
      void rs.advanceTimersByTime(COMPUTER_SCROLL_THROTTLE_MS);
    });
    expect(sent).toHaveLength(3);
    expect(sent[2]).toMatchObject({ direction: "down", amount: 3 });
  });

  function advance(ms: number) {
    act(() => {
      void rs.advanceTimersByTime(ms);
    });
  }

  it.each([
    ["deltaY", "down", -120, "up"],
    ["deltaX", "right", -120, "left"],
    ["deltaY", "down", 120, "down"],
  ] as const)(
    "discards capped %s backlog after a pause (%s then %i px)",
    (axis, forward, nextDelta, direction) => {
      rs.useFakeTimers();
      const { stage, sent } = renderWithFrame({ stream: controlling });
      const wheel = (delta: number) =>
        fireEvent.wheel(stage, { [axis]: delta });

      wheel(120);
      advance(0);
      // The next 30 lines hit the 20-line cap, leaving 10 lines pending.
      wheel(1200);
      advance(1500);
      wheel(nextDelta);
      advance(0);
      expect(sent).toMatchObject([
        { direction: forward, amount: 3 },
        { direction: forward, amount: 20 },
        { direction, amount: 3 },
      ]);
    },
  );

  it("accumulates small trackpad deltas across multiple throttle windows", () => {
    rs.useFakeTimers();
    const { stage, sent } = renderWithFrame({ stream: controlling });

    // The first step leaves 8px. Four more 8px events complete another line.
    fireEvent.wheel(stage, { deltaY: 48 });
    for (let i = 0; i < 4; i++) {
      advance(COMPUTER_SCROLL_THROTTLE_MS / 2);
      fireEvent.wheel(stage, { deltaY: 8 });
    }
    advance(COMPUTER_SCROLL_THROTTLE_MS);
    expect(sent).toMatchObject([
      { direction: "down", amount: 1 },
      { direction: "down", amount: 1 },
    ]);
  });

  it.each([
    ["down", { deltaMode: 1, deltaY: 1 }, 5],
    ["left", { deltaX: -20 }, 4],
  ] as const)(
    "accumulates slow wheel ticks scrolling %s across pauses",
    (direction, tick, count) => {
      rs.useFakeTimers();
      const { stage, sent } = renderWithFrame({ stream: controlling });

      // Five 16px line-mode ticks or four 20px movements make two lines.
      for (let i = 0; i < count; i++) {
        fireEvent.wheel(stage, tick);
        advance(200);
      }
      expect(sent).toMatchObject([
        { direction, amount: 1 },
        { direction, amount: 1 },
      ]);
    },
  );

  it("drops sub-line motion on reversal or a change of axis after a pause", () => {
    rs.useFakeTimers();
    const { stage, sent } = renderWithFrame({ stream: controlling });

    fireEvent.wheel(stage, { deltaY: 30 });
    advance(200);
    fireEvent.wheel(stage, { deltaY: -40 });
    advance(200);
    fireEvent.wheel(stage, { deltaX: 20 });
    advance(200);
    fireEvent.wheel(stage, { deltaY: 20 });
    advance(200);
    fireEvent.wheel(stage, { deltaX: 20 });
    advance(200);
    expect(sent).toMatchObject([{ direction: "up", amount: 1 }]);
  });

  it("types a local paste and refuses one that is too long", () => {
    const { stage, sent } = renderWithFrame({ stream: controlling });
    fireEvent.paste(stage, {
      clipboardData: { getData: () => "hunter2" },
    });
    expect(sent).toEqual([{ type: "text", text: "hunter2" }]);

    fireEvent.paste(stage, {
      clipboardData: {
        getData: () => "x".repeat(COMPUTER_PASTE_MAX_LENGTH + 1),
      },
    });
    expect(sent).toHaveLength(1);
    expect(screen.getByTestId("computer-input-notice").textContent).toContain(
      copy.pasteTooLong(COMPUTER_PASTE_MAX_LENGTH),
    );
  });

  it("releases from the header while in control", () => {
    const { view } = renderWithFrame({ stream: controlling });
    fireEvent.click(screen.getByRole("button", { name: copy.release }));
    expect(view.release).toHaveBeenCalledTimes(1);
  });

  it("announces a rejected input and lets the user dismiss it", () => {
    const { view } = renderWithFrame({
      stream: { rejection: { reason: "CONTROLLER_BUSY", sequence: 1 } },
    });
    expect(screen.getByTestId("computer-input-notice").textContent).toContain(
      copy.rejected.CONTROLLER_BUSY,
    );
    fireEvent.click(screen.getByRole("button", { name: copy.dismiss }));
    expect(view.stream.dismissRejection).toHaveBeenCalledTimes(1);
  });

  it("does not look pending once retries are exhausted", () => {
    const { view } = renderWithFrame({
      stream: {
        status: "closed",
        closedReason: "connection_failed",
        controller: null,
      },
    });
    expect(screen.getByText(copy.connectionFailed)).not.toBeNull();
    expect(screen.queryByText(copy.retrying)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: copy.reconnect }));
    expect(view.stream.reconnect).toHaveBeenCalledTimes(1);
  });

  it("shows an ended session", () => {
    mocks.view = fakeView({
      stream: { status: "ended", controller: null },
    }).view;
    render(withI18n(<ComputerSessionPanel />));
    expect(screen.getByText(copy.sessionEnded)).not.toBeNull();
  });
});

describe("formatComputerLease", () => {
  it("formats minutes and hours and never goes negative", () => {
    expect(formatComputerLease(125_400)).toBe("2:05");
    expect(formatComputerLease(3_725_000)).toBe("1:02:05");
    expect(formatComputerLease(-5_000)).toBe("0:00");
  });
});
