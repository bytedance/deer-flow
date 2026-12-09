import {
  afterEach,
  beforeEach,
  describe,
  expect,
  rs,
  test,
} from "@rstest/core";
import { act, cleanup, renderHook } from "@testing-library/react";

rs.mock("@/core/computer/api", () => ({
  computerStreamURL: (threadId: string) => `ws://example.test/${threadId}`,
}));

import {
  COMPUTER_TEXT_COALESCE_MS,
  useComputerStream,
} from "@/components/workspace/computer/use-computer-stream";

class FakeWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 3;
  static instances: FakeWebSocket[] = [];

  readonly url: string;
  readyState = FakeWebSocket.CONNECTING;
  binaryType = "";
  closeCalls = 0;
  sent: unknown[] = [];
  onopen: (() => void) | null = null;
  onclose: ((event?: { code: number }) => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((message: { data: unknown }) => void) | null = null;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  send(data: string) {
    this.sent.push(JSON.parse(data));
  }

  close() {
    this.closeCalls += 1;
    this.readyState = FakeWebSocket.CLOSED;
  }

  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  receive(payload: object) {
    this.onmessage?.({ data: JSON.stringify(payload) });
  }

  disconnect(code = 1006) {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code });
  }
}

const HELLO = {
  type: "hello",
  backend: "remote_cua",
  controller: "idle",
  human_input: true,
  lease_expires_in_seconds: 600,
  takeover_requested: true,
  takeover_reason: "Log in",
};

beforeEach(() => {
  rs.stubGlobal("WebSocket", FakeWebSocket as unknown as typeof WebSocket);
});

afterEach(() => {
  cleanup();
  rs.useRealTimers();
  rs.restoreAllMocks();
  rs.unstubAllGlobals();
  FakeWebSocket.instances = [];
});

function connect(onSessionChanged?: () => void) {
  const hook = renderHook(
    ({ enabled }) => useComputerStream("thread-1", enabled, onSessionChanged),
    { initialProps: { enabled: true } },
  );
  const socket = FakeWebSocket.instances.at(-1)!;
  act(() => {
    socket.open();
    socket.receive(HELLO);
  });
  return { ...hook, socket };
}

const CLICK = {
  type: "click",
  nx: 0.5,
  ny: 0.5,
  button: "left",
  count: 1,
} as const;

describe("useComputerStream", () => {
  test("opens no socket until the live view is enabled", () => {
    const { result, rerender } = renderHook(
      ({ enabled }) => useComputerStream("thread-1", enabled),
      { initialProps: { enabled: false } },
    );
    expect(FakeWebSocket.instances).toHaveLength(0);
    expect(result.current.state.status).toBe("idle");

    rerender({ enabled: true });
    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(FakeWebSocket.instances[0]!.url).toBe("ws://example.test/thread-1");
    expect(result.current.state.status).toBe("connecting");
  });

  test("sends human input only while this client holds control", () => {
    const { result, socket } = connect();
    expect(result.current.state.controller).toBe("idle");

    act(() => {
      expect(result.current.sendInput(CLICK)).toBe(false);
    });
    expect(socket.sent).toEqual([]);

    act(() => {
      expect(result.current.requestTakeover()).toBe(true);
    });
    expect(socket.sent).toEqual([{ type: "takeover" }]);
    expect(result.current.state.takeoverPending).toBe(true);
    // A second request while one is pending is not sent.
    act(() => {
      expect(result.current.requestTakeover()).toBe(false);
    });

    act(() => {
      socket.receive({ type: "control", controller: "human", you: true });
    });
    act(() => {
      expect(result.current.sendInput(CLICK)).toBe(true);
    });
    expect(socket.sent.at(-1)).toEqual(CLICK);

    act(() => {
      result.current.release();
      // Input stops in the same tick as the release, before the server answers.
      expect(result.current.sendInput(CLICK)).toBe(false);
    });
    expect(socket.sent.at(-1)).toEqual({ type: "release" });
    act(() => {
      socket.receive({ type: "control", controller: "idle", you: false });
    });
    expect(result.current.state).toMatchObject({
      controller: "idle",
      you: false,
    });
  });

  test("a rejected takeover settles with its reason", () => {
    const { result, socket } = connect();
    act(() => {
      result.current.requestTakeover();
      socket.receive({ type: "input_rejected", reason: "CONTROLLER_BUSY" });
    });
    expect(result.current.state.takeoverPending).toBe(false);
    expect(result.current.state.rejection?.reason).toBe("CONTROLLER_BUSY");
    act(() => result.current.dismissRejection());
    expect(result.current.state.rejection).toBeNull();
  });

  test("a lost connection drops control and reconnects with backoff", () => {
    rs.useFakeTimers();
    const onSessionChanged = rs.fn();
    const { result, socket } = connect(onSessionChanged);
    act(() => {
      result.current.requestTakeover();
      socket.receive({ type: "control", controller: "human", you: true });
    });

    act(() => socket.disconnect());
    expect(result.current.state).toMatchObject({
      status: "closed",
      closedReason: "connection_failed",
      you: false,
      controller: null,
    });
    expect(result.current.retrying).toBe(true);
    expect(onSessionChanged).toHaveBeenCalled();
    act(() => {
      expect(result.current.sendInput(CLICK)).toBe(false);
    });

    act(() => {
      void rs.advanceTimersByTime(800);
    });
    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(result.current.state.status).toBe("connecting");
  });

  test("a silent handshake times out into the bounded retry", () => {
    rs.useFakeTimers();
    const { result } = renderHook(() => useComputerStream("thread-1", true));
    const first = FakeWebSocket.instances[0]!;
    act(() => {
      void rs.advanceTimersByTime(10_000);
    });
    expect(first.closeCalls).toBe(1);
    expect(result.current.state.closedReason).toBe("handshake_timeout");
    // A late event from the retired attempt changes nothing.
    act(() => first.open());
    expect(result.current.state.status).toBe("closed");
  });

  test("stops retrying after the attempt budget and offers a reconnect", () => {
    rs.useFakeTimers();
    const { result } = renderHook(() => useComputerStream("thread-1", true));
    for (let attempt = 0; attempt < 7; attempt += 1) {
      act(() => FakeWebSocket.instances.at(-1)!.disconnect());
      act(() => {
        void rs.advanceTimersByTime(10_000);
      });
    }
    expect(FakeWebSocket.instances).toHaveLength(7);
    expect(result.current.retrying).toBe(false);
    expect(result.current.state.status).toBe("closed");

    act(() => result.current.reconnect());
    expect(FakeWebSocket.instances).toHaveLength(8);
    expect(result.current.state.status).toBe("connecting");
  });

  test("a closed session ends the stream without reconnecting", () => {
    rs.useFakeTimers();
    const onSessionChanged = rs.fn();
    const { result, socket } = connect(onSessionChanged);
    act(() => {
      socket.receive({ type: "closed", reason: "SESSION_ENDED" });
      socket.disconnect(4410);
    });
    expect(result.current.state.status).toBe("ended");
    expect(result.current.retrying).toBe(false);
    expect(onSessionChanged).toHaveBeenCalled();
    act(() => {
      void rs.advanceTimersByTime(60_000);
    });
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  test("close code 4410 alone also ends the session", () => {
    const { result, socket } = connect();
    act(() => socket.disconnect(4410));
    expect(result.current.state.status).toBe("ended");
  });

  test("disabling closes the socket, which releases control on the Gateway", () => {
    const { result, rerender, socket } = connect();
    act(() => {
      result.current.requestTakeover();
      socket.receive({ type: "control", controller: "human", you: true });
    });
    rerender({ enabled: false });
    expect(socket.closeCalls).toBe(1);
    expect(result.current.state.status).toBe("idle");
    expect(result.current.state.you).toBe(false);
  });

  test("unmounting closes the socket and ignores its late events", () => {
    rs.useFakeTimers();
    const { result, unmount, socket } = connect();
    act(() => {
      result.current.requestTakeover();
      socket.receive({ type: "control", controller: "human", you: true });
    });
    const stream = result.current;
    unmount();
    expect(socket.closeCalls).toBe(1);
    // Nothing from the gone view reaches the desktop or reconnects.
    socket.sent = [];
    act(() => {
      expect(stream.sendInput(CLICK)).toBe(false);
      socket.disconnect();
      void rs.advanceTimersByTime(60_000);
    });
    expect(socket.sent).toEqual([]);
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  function takeControl(
    result: { current: ReturnType<typeof useComputerStream> },
    socket: FakeWebSocket,
  ) {
    act(() => {
      result.current.requestTakeover();
      socket.receive({ type: "control", controller: "human", you: true });
    });
    socket.sent = [];
  }

  test("coalesces typed characters into one text message", () => {
    rs.useFakeTimers();
    const { result, socket } = connect();
    takeControl(result, socket);
    act(() => {
      for (const text of ["h", "e", "l", "l", "o"]) {
        expect(result.current.sendInput({ type: "text", text })).toBe(true);
      }
    });
    expect(socket.sent).toEqual([]);
    act(() => {
      void rs.advanceTimersByTime(COMPUTER_TEXT_COALESCE_MS);
    });
    expect(socket.sent).toEqual([{ type: "text", text: "hello" }]);
  });

  test("sends buffered text before a key, a click and a release", () => {
    rs.useFakeTimers();
    const { result, socket } = connect();
    takeControl(result, socket);
    act(() => {
      result.current.sendInput({ type: "text", text: "a" });
      result.current.sendInput({ type: "key", key: "return", modifiers: [] });
      result.current.sendInput({ type: "text", text: "b" });
      result.current.sendInput(CLICK);
      result.current.sendInput({ type: "text", text: "c" });
      result.current.release();
    });
    expect(socket.sent).toEqual([
      { type: "text", text: "a" },
      { type: "key", key: "return", modifiers: [] },
      { type: "text", text: "b" },
      CLICK,
      { type: "text", text: "c" },
      { type: "release" },
    ]);
  });

  test("flushes a full text buffer at the protocol limit", () => {
    rs.useFakeTimers();
    const { result, socket } = connect();
    takeControl(result, socket);
    act(() => {
      result.current.sendInput({ type: "text", text: "x".repeat(1999) });
      result.current.sendInput({ type: "text", text: "yz" });
    });
    expect(socket.sent).toEqual([{ type: "text", text: "x".repeat(1999) }]);
    act(() => {
      void rs.advanceTimersByTime(COMPUTER_TEXT_COALESCE_MS);
    });
    expect(socket.sent.at(-1)).toEqual({ type: "text", text: "yz" });
  });

  test("discards buffered text when control or the connection is lost", () => {
    rs.useFakeTimers();
    const { result, socket } = connect();
    takeControl(result, socket);
    act(() => {
      result.current.sendInput({ type: "text", text: "lost" });
      socket.receive({ type: "input_rejected", reason: "NOT_CONTROLLER" });
      void rs.advanceTimersByTime(COMPUTER_TEXT_COALESCE_MS);
    });
    expect(socket.sent).toEqual([]);

    takeControl(result, socket);
    act(() => {
      result.current.sendInput({ type: "text", text: "gone" });
      socket.disconnect();
      void rs.advanceTimersByTime(COMPUTER_TEXT_COALESCE_MS);
    });
    expect(socket.sent).toEqual([]);
  });

  test("ignores malformed server messages", () => {
    const { result, socket } = connect();
    act(() => {
      socket.onmessage?.({ data: "not json" });
      socket.receive({ type: "control", controller: "root", you: true });
    });
    expect(result.current.state.controller).toBe("idle");
    expect(result.current.state.you).toBe(false);
  });
});
