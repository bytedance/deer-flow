import { afterEach, beforeEach, describe, expect, it, rs } from "@rstest/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";

import {
  ComputerViewProvider,
  useComputerHeldByYou,
  useMaybeComputerView,
  type ComputerViewContextValue,
} from "@/components/workspace/computer/context";
import { ComputerTakeoverCard } from "@/components/workspace/messages/computer-takeover-card";
import {
  closeComputerSession,
  fetchComputerSession,
  INACTIVE_COMPUTER_SESSION,
  type ComputerSessionStatus,
} from "@/core/computer/api";
import { enUS } from "@/core/i18n/locales/en-US";

rs.mock("@/core/computer/api", () => ({
  INACTIVE_COMPUTER_SESSION: {
    active: false,
    backend: null,
    scope: null,
    controller: null,
    leaseExpiresInSeconds: null,
    streamAvailable: false,
    takeoverRequested: false,
    takeoverReason: null,
  },
  fetchComputerSession: rs.fn(),
  closeComputerSession: rs.fn(),
  computerStreamURL: (threadId: string) => `ws://example.test/${threadId}`,
}));
rs.mock("@/core/i18n/hooks", () => ({ useI18n: () => ({ t: enUS }) }));
rs.mock("sonner", () => ({ toast: { success: rs.fn(), error: rs.fn() } }));

const mockedFetchSession = rs.mocked(fetchComputerSession);
const mockedCloseSession = rs.mocked(closeComputerSession);

class FakeWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSED = 3;
  static instances: FakeWebSocket[] = [];

  readonly url: string;
  readyState = FakeWebSocket.CONNECTING;
  binaryType = "";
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
    this.readyState = FakeWebSocket.CLOSED;
  }

  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  receive(payload: object) {
    this.onmessage?.({ data: JSON.stringify(payload) });
  }

  disconnect() {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.({ code: 1006 });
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

const REMOTE_SESSION: ComputerSessionStatus = {
  active: true,
  backend: "remote_cua",
  scope: "full",
  controller: "idle",
  leaseExpiresInSeconds: 600,
  streamAvailable: true,
  takeoverRequested: true,
  takeoverReason: "Log in",
};

let latest: ComputerViewContextValue | null = null;
let heldByYou = false;
function Probe() {
  latest = useMaybeComputerView();
  heldByYou = useComputerHeldByYou();
  return null;
}

function renderProvider(
  props: { enabled: boolean; activityKey?: number },
  children?: ReactNode,
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const ui = (next: { enabled: boolean; activityKey?: number }): ReactNode => (
    <QueryClientProvider client={client}>
      <ComputerViewProvider
        activityKey={next.activityKey ?? 1}
        enabled={next.enabled}
        threadId="thread-1"
      >
        <Probe />
        {children}
      </ComputerViewProvider>
    </QueryClientProvider>
  );
  const result = render(ui(props));
  return {
    ...result,
    update: (next: { enabled: boolean; activityKey?: number }) =>
      result.rerender(ui(next)),
  };
}

beforeEach(() => {
  rs.stubGlobal("WebSocket", FakeWebSocket as unknown as typeof WebSocket);
  mockedFetchSession.mockReset();
  mockedCloseSession.mockReset();
  latest = null;
  heldByYou = false;
});

afterEach(() => {
  cleanup();
  rs.useRealTimers();
  rs.restoreAllMocks();
  rs.unstubAllGlobals();
  FakeWebSocket.instances = [];
});

describe("ComputerViewProvider", () => {
  it("sends no request and opens no socket while disabled", () => {
    renderProvider({ enabled: false });
    expect(mockedFetchSession).not.toHaveBeenCalled();
    expect(FakeWebSocket.instances).toHaveLength(0);
    expect(latest).toBeNull();
  });

  it("attaches to a remote stream and sends a queued takeover after hello", async () => {
    mockedFetchSession.mockResolvedValue(REMOTE_SESSION);
    renderProvider({ enabled: true });
    await waitFor(() => expect(latest?.liveAvailable).toBe(true));
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    const socket = FakeWebSocket.instances[0]!;

    // Take over before the socket is ready: nothing goes out yet.
    act(() => latest!.requestTakeover());
    expect(socket.sent).toEqual([]);

    act(() => socket.open());
    expect(socket.sent).toEqual([]);
    act(() =>
      socket.receive({
        type: "hello",
        backend: "remote_cua",
        controller: "idle",
        human_input: true,
        lease_expires_in_seconds: 600,
        takeover_requested: true,
        takeover_reason: "Log in",
      }),
    );
    await waitFor(() => expect(socket.sent).toEqual([{ type: "takeover" }]));
    expect(heldByYou).toBe(false);

    // Overlays step aside only while this browser holds control.
    act(() =>
      socket.receive({ type: "control", controller: "human", you: true }),
    );
    await waitFor(() => expect(heldByYou).toBe(true));
    act(() =>
      socket.receive({ type: "control", controller: "idle", you: false }),
    );
    await waitFor(() => expect(heldByYou).toBe(false));
  });

  for (const answer of ["Done", "Cancel"]) {
    for (const delayed of ["hello", "grant"]) {
      it(`settles takeover before ${answer} with a delayed ${delayed}`, async () => {
        mockedFetchSession.mockResolvedValue(REMOTE_SESSION);
        const submit = rs.fn(async () => true);
        renderProvider(
          { enabled: true },
          <ComputerTakeoverCard
            request={{
              version: 1,
              kind: "human_input_request",
              source: "computer_takeover",
              request_id: "r1",
              question: "Log in",
              input_mode: "single_choice",
            }}
            onSubmit={submit}
          />,
        );
        await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
        const socket = FakeWebSocket.instances[0]!;
        act(() => {
          socket.open();
          if (delayed === "grant") socket.receive(HELLO);
        });
        const click = (name: string) =>
          fireEvent.click(screen.getByRole("button", { name }));
        click("Take over");
        await act(async () => {
          click(answer);
        });
        if (delayed === "hello") {
          act(() => socket.receive(HELLO));
          expect(socket.sent).toEqual([]);
        } else {
          expect(submit).not.toHaveBeenCalled();
          expect(socket.sent).toEqual([{ type: "takeover" }]);
          act(() =>
            socket.receive({ type: "control", controller: "human", you: true }),
          );
          expect(socket.sent).toEqual([
            { type: "takeover" },
            { type: "release" },
          ]);
          expect(submit).not.toHaveBeenCalled();
          await act(async () =>
            socket.receive({ type: "control", controller: "idle", you: false }),
          );
        }
        expect(submit).toHaveBeenCalledTimes(1);
        expect(heldByYou).toBe(false);
      });
    }
  }

  it("keeps a queued takeover through a retry and drops it once retries run out", async () => {
    mockedFetchSession.mockResolvedValue(REMOTE_SESSION);
    renderProvider({ enabled: true });
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    rs.useFakeTimers();

    // A retry still serves the takeover the user asked for.
    act(() => latest!.requestTakeover());
    act(() => FakeWebSocket.instances.at(-1)!.disconnect());
    act(() => {
      void rs.advanceTimersByTime(10_000);
    });
    const retried = FakeWebSocket.instances.at(-1)!;
    act(() => {
      retried.open();
      retried.receive(HELLO);
    });
    expect(retried.sent).toEqual([{ type: "takeover" }]);

    // Once the retry budget is spent, a later Reconnect only watches.
    act(() => retried.disconnect());
    act(() => latest!.requestTakeover());
    for (let attempt = 0; attempt < 7; attempt += 1) {
      act(() => {
        void rs.advanceTimersByTime(10_000);
      });
      act(() => FakeWebSocket.instances.at(-1)!.disconnect());
    }
    expect(latest!.stream.retrying).toBe(false);
    expect(latest!.stream.state.status).toBe("closed");

    act(() => latest!.stream.reconnect());
    const watcher = FakeWebSocket.instances.at(-1)!;
    act(() => {
      watcher.open();
      watcher.receive(HELLO);
    });
    expect(watcher.sent).toEqual([]);
  });

  it("opens no socket for the local driver, which has no live stream", async () => {
    mockedFetchSession.mockResolvedValue({
      ...REMOTE_SESSION,
      backend: "local_cua_driver",
      streamAvailable: false,
    });
    renderProvider({ enabled: true });
    await waitFor(() => expect(latest?.session?.active).toBe(true));
    expect(latest?.liveAvailable).toBe(false);
    act(() => latest!.requestTakeover());
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it("refreshes the status when Computer Use activity changes", async () => {
    mockedFetchSession.mockResolvedValue(INACTIVE_COMPUTER_SESSION);
    const { update } = renderProvider({ enabled: true, activityKey: 1 });
    await waitFor(() => expect(mockedFetchSession).toHaveBeenCalledTimes(1));

    mockedFetchSession.mockResolvedValue(REMOTE_SESSION);
    update({ enabled: true, activityKey: 2 });
    await waitFor(() => expect(mockedFetchSession).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(latest?.session?.active).toBe(true));
  });

  it("refreshes when session start finishes during the initial status read", async () => {
    let finishFirstRead!: (status: ComputerSessionStatus) => void;
    const firstRead = new Promise<ComputerSessionStatus>((resolve) => {
      finishFirstRead = resolve;
    });
    mockedFetchSession.mockReturnValueOnce(firstRead);
    mockedFetchSession.mockResolvedValue(REMOTE_SESSION);
    const { update } = renderProvider({ enabled: true, activityKey: 1 });
    await waitFor(() => expect(mockedFetchSession).toHaveBeenCalledTimes(1));

    update({ enabled: true, activityKey: 2 });
    await act(async () => {
      finishFirstRead(INACTIVE_COMPUTER_SESSION);
      await firstRead;
    });

    await waitFor(() => expect(mockedFetchSession).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(latest?.liveAvailable).toBe(true));
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it("ends the session once and replaces the cached status", async () => {
    mockedFetchSession.mockResolvedValueOnce(REMOTE_SESSION);
    mockedFetchSession.mockResolvedValue(INACTIVE_COMPUTER_SESSION);
    mockedCloseSession.mockResolvedValue({ closed: true });
    renderProvider({ enabled: true });
    await waitFor(() => expect(latest?.session?.active).toBe(true));

    let ended = false;
    await act(async () => {
      ended = await latest!.endSession();
    });
    expect(ended).toBe(true);
    expect(mockedCloseSession).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(latest?.session?.active).toBe(false));
  });

  it("reports a failed end without retrying it", async () => {
    mockedFetchSession.mockResolvedValue(REMOTE_SESSION);
    mockedCloseSession.mockRejectedValue(new Error("Gateway unavailable"));
    renderProvider({ enabled: true });
    await waitFor(() => expect(latest?.session?.active).toBe(true));

    let ended = true;
    await act(async () => {
      ended = await latest!.endSession();
    });
    expect(ended).toBe(false);
    expect(mockedCloseSession).toHaveBeenCalledTimes(1);
    expect(latest?.session?.active).toBe(true);
  });
});
